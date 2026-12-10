#include <sys/file.h>
#include <sys/ioctl.h>
#include <linux/spi/spidev.h>

#include <algorithm>
#include <array>
#include <atomic>
#include <cassert>
#include <cmath>
#include <cstring>
#include <iomanip>
#include <random>
#include <sstream>

#include "common/util.h"
#include "common/timing.h"
#include "common/swaglog.h"
#include "panda/board/comms_definitions.h"
#include "selfdrive/pandad/panda_comms.h"


// protocol, see panda/board/drivers/spi.h
#define SPI_SLAVE_READY 0x3CU
#define SPI_ACK 0xC3U
#define SPI_NACK 0x5AU
#define SPI_POLL 0xFFU  // filler while reading the response, never a valid request

#define SPI_CRC_SIZE 4U
#define SPI_XFER_SIZE (SPI_BUF_SIZE - 0x40)  // bulk chunk size, leaves room for the protocol overhead
#define SPI_FIRST_READ_SIZE (1024 - sizeof(spi_resp_header) - SPI_CRC_SIZE)  // reads are usually small, start small


enum SpiError {
  NACK = -2,
  ACK_TIMEOUT = -3,
  SILENT = -4,
  SENDCAN_EXPIRED = -5,
};

const unsigned int SPI_MIN_TIMEOUT = 100; // milliseconds
const double SPI_SILENT_TIMEOUT = 1000;  // milliseconds, longer than the slowest request takes on the panda
const std::string SPI_DEVICE = "/dev/spidev0.0";

namespace {
struct SpiOperation {
  enum Kind { BULK_READ, BULK_WRITE, CONTROL_READ, CONTROL_WRITE, NONE } kind = NONE;
  unsigned int endpoint = 0, request = 0;
  const char *name() const {
    static constexpr const char *names[] = {"bulk_read", "bulk_write", "control_read", "control_write", "none"};
    return names[kind];
  }
};

// Register on contention only. A registered waiter's stack object stays alive
// until it acquires hw_lock. Only the thread holding hw_lock reads or updates it.
class LockEx {
  inline static std::array<std::atomic<LockEx *>, 4> waiters{};
  const int fd;
  std::recursive_mutex &m;
  const SpiOperation op;
  uint64_t mutex_acquired_ns;
  bool observed = false;
  unsigned int owners = 0;
  std::array<uint64_t, 4> busy_by_kind{};
  SpiOperation longest;
  uint64_t longest_ns = 0;

public:
  const uint64_t started_ns = nanos_since_boot();
  uint64_t acquired_ns;

  LockEx(int fd_, std::recursive_mutex &m_, SpiOperation op_) : fd(fd_), m(m_), op(op_) {
    std::atomic<LockEx *> *registered = nullptr;
    if (!m.try_lock()) {
      for (auto &slot : waiters) {
        LockEx *empty = nullptr;
        if (slot.compare_exchange_strong(empty, this)) {
          registered = &slot;
          break;
        }
      }
      m.lock();
    }
    mutex_acquired_ns = nanos_since_boot();
    if (registered != nullptr) {
      registered->store(nullptr);
      observed = true;
    }
    flock(fd, LOCK_EX);
    acquired_ns = nanos_since_boot();
  }

  ~LockEx() {
    flock(fd, LOCK_UN);
    const uint64_t released_ns = nanos_since_boot();
    for (auto &slot : waiters) {
      if (LockEx *waiting = slot.load()) {
        const uint64_t overlap_start = std::max(mutex_acquired_ns, waiting->started_ns);
        if (overlap_start < released_ns) {
          const uint64_t overlap = released_ns - overlap_start;
          waiting->owners++;
          waiting->busy_by_kind[op.kind] += overlap;
          if (overlap > waiting->longest_ns) {
            waiting->longest = op;
            waiting->longest_ns = overlap;
          }
        }
      }
    }
    m.unlock();

    const uint64_t mutex_ns = mutex_acquired_ns - started_ns;
    const uint64_t flock_ns = acquired_ns - mutex_acquired_ns;
    const uint64_t hold_ns = released_ns - acquired_ns;
    const uint64_t worst_ns = std::max({mutex_ns, flock_ns, hold_ns});
    static thread_local uint64_t last_report_ns = 0;
    constexpr uint64_t second_ns = 1'000'000'000;
    if (worst_ns >= 25'000'000 && (released_ns - last_report_ns >= second_ns || worst_ns >= second_ns)) {
      last_report_ns = released_ns;
      const uint64_t busy_ns = busy_by_kind[0] + busy_by_kind[1] + busy_by_kind[2] + busy_by_kind[3];
      LOGE("SPI: lock diagnostic | mono=%.3f | start_mono=%.3f | op=%s | endpoint=0x%02x | request=0x%02x | "
           "mutex_ms=%.1f | flock_ms=%.1f | hold_ms=%.1f | observed=%u | owners=%u | busy_ms=%.1f | "
           "longest_op=%s | longest_endpoint=0x%02x | longest_request=0x%02x | longest_ms=%.1f | "
           "bulk_read_ms=%.1f | bulk_write_ms=%.1f | control_read_ms=%.1f | control_write_ms=%.1f",
           released_ns / 1e9, started_ns / 1e9, op.name(), op.endpoint, op.request,
           mutex_ns / 1e6, flock_ns / 1e6, hold_ns / 1e6, (unsigned int)observed, owners, busy_ns / 1e6,
           longest.name(), longest.endpoint, longest.request, longest_ns / 1e6,
           busy_by_kind[0] / 1e6, busy_by_kind[1] / 1e6, busy_by_kind[2] / 1e6, busy_by_kind[3] / 1e6);
    }
  }
};
}  // namespace

#define SPILOG(fn, fmt, ...) do {  \
      fn(fmt, ## __VA_ARGS__);     \
      fn("  %d / 0x%x / %d / %d / tx: %s", \
         xfer_count, header.endpoint, header.tx_len, header.rx_len, \
         util::hexdump(tx_buf + sizeof(header), std::min((int)header.tx_len, 8)).c_str()); \
      } while (0)

PandaSpiHandle::PandaSpiHandle(std::string serial) {
  int ret;
  const int uid_len = 12;
  uint8_t uid[uid_len] = {0};

  uint32_t spi_mode = SPI_MODE_0;
  uint8_t spi_bits_per_word = 8;

  // 50MHz is the max of the 845. note that some older
  // revs of the comma three may not support this speed
  uint32_t spi_speed = 50000000;
  try {
    if (!util::file_exists(SPI_DEVICE)) {
      throw std::runtime_error("Error connecting to panda: SPI device not found");
    }

    spi_fd = open(SPI_DEVICE.c_str(), O_RDWR);
    if (spi_fd < 0) {
      LOGE("failed opening SPI device %d", spi_fd);
      throw std::runtime_error("Error connecting to panda: failed to open SPI device");
    }

    // SPI settings
    util::safe_ioctl(spi_fd, SPI_IOC_WR_MODE, &spi_mode, "failed setting SPI mode");
    util::safe_ioctl(spi_fd, SPI_IOC_WR_MAX_SPEED_HZ, &spi_speed, "failed setting SPI speed");
    util::safe_ioctl(spi_fd, SPI_IOC_WR_BITS_PER_WORD, &spi_bits_per_word, "failed setting SPI bits per word");

    // get hw UID/serial
    ret = control_read(0xc3, 0, 0, uid, uid_len, 500);
    if (ret == uid_len) {
      std::stringstream stream;
      for (int i = 0; i < uid_len; i++) {
        stream << std::hex << std::setw(2) << std::setfill('0') << int(uid[i]);
      }
      hw_serial = stream.str();
    } else {
      LOGD("failed to get serial %d", ret);
      throw std::runtime_error("Error connecting to panda: failed to get serial");
    }

    if (!serial.empty() && (serial != hw_serial)) {
      throw std::runtime_error("Error connecting to panda: serial mismatch");
    }

  } catch (...) {
    cleanup();
    throw;
  }
  return;
}

PandaSpiHandle::~PandaSpiHandle() {
  std::lock_guard lk(hw_lock);
  cleanup();
}

void PandaSpiHandle::cleanup() {
  if (spi_fd != -1) {
    close(spi_fd);
    spi_fd = -1;
  }
}



int PandaSpiHandle::control_write(uint8_t request, uint16_t param1, uint16_t param2, unsigned int timeout) {
  ControlPacket_t packet = {
    .request = request,
    .param1 = param1,
    .param2 = param2,
    .length = 0
  };
  return spi_transfer_retry(0, (uint8_t *) &packet, sizeof(packet), NULL, 0, timeout);
}

int PandaSpiHandle::control_read(uint8_t request, uint16_t param1, uint16_t param2, unsigned char *data, uint16_t length, unsigned int timeout) {
  ControlPacket_t packet = {
    .request = request,
    .param1 = param1,
    .param2 = param2,
    .length = length
  };
  return spi_transfer_retry(0, (uint8_t *) &packet, sizeof(packet), data, length, timeout);
}

int PandaSpiHandle::bulk_write(unsigned char endpoint, unsigned char* data, int length, unsigned int timeout, uint64_t send_deadline_ns) {
  for (int pos = 0; pos < length; pos += SPI_XFER_SIZE) {
    int ret = spi_transfer_retry(endpoint, data + pos, std::min(SPI_XFER_SIZE, length - pos), NULL, 0, timeout, send_deadline_ns);
    if (ret < 0) {
      return ret;
    }
  }
  return length;
}

int PandaSpiHandle::bulk_read(unsigned char endpoint, unsigned char* data, int length, unsigned int timeout) {
  int pos = 0;
  while (pos < length) {
    int to_read = std::min(pos == 0 ? (int)SPI_FIRST_READ_SIZE : SPI_XFER_SIZE, length - pos);
    int ret = spi_transfer_retry(endpoint, NULL, 0, data + pos, to_read, timeout);
    if (ret < 0) {
      return ret;
    }
    pos += ret;
    if (ret < to_read) {
      break;
    }
  }
  return pos;
}

std::vector<std::string> PandaSpiHandle::list() {
  try {
    PandaSpiHandle sh("");
    return {sh.hw_serial};
  } catch (std::exception &e) {
    // no panda on SPI
  }
  return {};
}

// random, so it's never the same as another request the panda just handled, even from another client
static uint32_t random_id() {
  static thread_local std::mt19937 rng{std::random_device{}()};
  return rng();
}

// standard CRC-32, same as zlib's crc32()
static uint32_t crc32(const uint8_t *data, uint32_t len) {
  static const auto table = [] {
    std::array<uint32_t, 256> t{};
    for (uint32_t i = 0; i < 256; i++) {
      uint32_t c = i;
      for (int j = 0; j < 8; j++) {
        c = (c & 1) ? (0xEDB88320U ^ (c >> 1)) : (c >> 1);
      }
      t[i] = c;
    }
    return t;
  }();

  uint32_t crc = 0xFFFFFFFFU;
  for (uint32_t i = 0; i < len; i++) {
    crc = table[(crc ^ data[i]) & 0xFFU] ^ (crc >> 8);
  }
  return crc ^ 0xFFFFFFFFU;
}

static void put_crc(uint8_t *data, uint32_t len) {
  uint32_t crc = crc32(data, len);
  memcpy(&data[len], &crc, sizeof(crc));
}

static bool check_crc(const uint8_t *data, uint32_t len) {
  uint32_t crc;
  memcpy(&crc, &data[len], sizeof(crc));
  return crc == crc32(data, len);
}


struct CanSendSpiDiagnostics {
  uint64_t reported_at_ns = 0;
  uint64_t first_at_ns = 0;
  uint64_t first_nack_ns = 0;
  uint64_t max_elapsed_ns = 0;
  uint64_t max_lock_wait_ns = 0;
  unsigned int acknowledged = 0;
  unsigned int expired = 0;
  unsigned int failed = 0;
  unsigned int nacks = 0;
  unsigned int silent = 0;
  unsigned int uncertain = 0;

  void record(uint64_t started_ns, uint64_t completed_ns, uint64_t lock_wait_ns, uint64_t nack_at_ns,
              int result, int nack_count, unsigned int silent_count, unsigned int uncertain_count) {
    constexpr uint64_t slow_ns = 25'000'000;
    const uint64_t elapsed_ns = completed_ns - started_ns;
    if (result < 0 || nack_count > 0 || silent_count > 0 || uncertain_count > 0 || elapsed_ns >= slow_ns) {
      if (first_at_ns == 0) {
        first_at_ns = started_ns;
      }
      if (first_nack_ns == 0) {
        first_nack_ns = nack_at_ns;
      }
      acknowledged += result >= 0;
      expired += result == SpiError::SENDCAN_EXPIRED;
      failed += result < 0 && result != SpiError::SENDCAN_EXPIRED;
      nacks += nack_count;
      silent += silent_count;
      uncertain += uncertain_count;
      max_elapsed_ns = std::max(max_elapsed_ns, elapsed_ns);
      max_lock_wait_ns = std::max(max_lock_wait_ns, lock_wait_ns);
    }

    if (first_at_ns != 0 && (reported_at_ns == 0 || completed_ns - reported_at_ns >= 1'000'000'000)) {
      // loggerd includes errorLogMessage in qlog. Report outside the SPI lock
      // and group subsequent slow or failed chunks into one record per second.
      LOGE("SPI: CAN TX diagnostic | mono=%.3f | first_mono=%.3f | first_nack_mono=%.3f | acknowledged=%u | expired=%u | failed=%u | "
           "nacks=%u | silent=%u | uncertain=%u | max_elapsed_ms=%.1f | max_lock_wait_ms=%.1f",
           completed_ns / 1e9, first_at_ns / 1e9, first_nack_ns / 1e9, acknowledged, expired, failed, nacks, silent, uncertain,
           max_elapsed_ns / 1e6, max_lock_wait_ns / 1e6);
      *this = {};
      reported_at_ns = completed_ns;
    }
  }
};

int PandaSpiHandle::spi_transfer_retry(uint8_t endpoint, uint8_t *tx_data, uint16_t tx_len, uint8_t *rx_data, uint16_t max_rx_len,
                                      unsigned int timeout, uint64_t send_deadline_ns) {
  const bool can_tx = endpoint == 3;
  const uint64_t started_ns = can_tx ? nanos_since_boot() : 0;
  // timeout of 0 means forever
  const double deadline = (timeout == 0) ? INFINITY : millis_since_boot() + std::max(timeout, SPI_MIN_TIMEOUT);

  // the id stays the same when we send the request again, so the panda never runs it twice
  uint32_t id = random_id();
  int ret;
  int nack_count = 0;
  uint64_t first_nack_ns = 0;
  uint64_t lock_wait_ns = 0;
  unsigned int silent_count = 0;
  unsigned int uncertain_count = 0;
  // After an uncertain response, retry the same ID so Panda can return its
  // cached result. A valid matching NACK means this ID was not admitted.
  bool new_request = true;
  while (true) {
    ret = spi_transfer(endpoint, id, tx_data, tx_len, rx_data, max_rx_len, deadline, new_request ? send_deadline_ns : 0,
                       can_tx ? &lock_wait_ns : nullptr);
    if (ret >= 0 || ret == SpiError::SENDCAN_EXPIRED) {
      break;
    }

    new_request = ret == SpiError::NACK;
    if (new_request) {
      // the panda NACKs while its CAN TX buffers are full. that's not a comms
      // failure, so retry without busy waiting. CAN admission still has its
      // separate deadline when the next SPI request starts.
      // a new id, since the panda would answer the same id with the same NACK
      id = random_id();
      nack_count += 1;
      // The SPI bus lock has been released. Log the start of the stall once
      // instead of formatting every NACK and payload prefix under that lock.
      if (nack_count == 1) {
        if (can_tx) {
          first_nack_ns = nanos_since_boot();
        } else {
          LOGD("SPI: got NACK | endpoint=0x%x | tx_len=%u | max_rx_len=%u", (unsigned int)endpoint,
               (unsigned int)tx_len, (unsigned int)max_rx_len);
        }
      }
      if (nack_count > 3) {
        usleep(std::clamp(nack_count*10, 200, 2000));
      }
    } else if (ret == SpiError::SILENT) {
      silent_count++;
      // the panda went quiet. let go of the bus for a bit, someone else might need it
      LOGW("SPI: panda isn't responding");
      usleep(10000);
    } else {
      uncertain_count++;
      if (millis_since_boot() > deadline) {
        break;
      }
    }

    // give other threads a chance to run
    std::this_thread::yield();
  }

  if (can_tx) {
    static thread_local CanSendSpiDiagnostics diagnostics;
    diagnostics.record(started_ns, nanos_since_boot(), lock_wait_ns, first_nack_ns, ret, nack_count, silent_count, uncertain_count);
  } else if (ret == SpiError::SENDCAN_EXPIRED) {
    LOGW("SPI: CAN send expired before admission | nacks=%d", nack_count);
  } else {
    if (nack_count > 1) {
      LOGD("SPI: NACK summary | endpoint=0x%x | nacks=%d | result=%d", (unsigned int)endpoint, nack_count, ret);
    }
    if (ret < 0) {
      SPILOG(LOGE, "SPI: transfer failed with %d", ret);
    }
  }
  return ret;
}

int PandaSpiHandle::lltransfer(spi_ioc_transfer &t) {
  static const double err_prob = std::stod(util::getenv("SPI_ERR_PROB", "-1"));
  auto chance = [](double p) { return (static_cast<double>(rand()) / RAND_MAX) < p; };
  auto corrupt = [&](uint64_t buf) {
    for (uint32_t i = 0; i < t.len; i++) {
      if (chance(0.1)) ((uint8_t*)buf)[i] = (uint8_t)(rand() % 256);
    }
  };

  if (err_prob > 0 && chance(err_prob)) {
    printf("transfer len error\n");
    t.len = rand() % SPI_BUF_SIZE;
  }
  if (err_prob > 0 && chance(err_prob) && t.tx_buf == (uint64_t)tx_buf) {
    printf("corrupting TX\n");
    corrupt(t.tx_buf);
  }

  int ret = util::safe_ioctl(spi_fd, SPI_IOC_MESSAGE(1), &t);
  if (err_prob > 0 && chance(err_prob)) {
    printf("ioctl error\n");
    ret = -1;
  }

  if (err_prob > 0 && chance(err_prob)) {
    printf("corrupting RX\n");
    corrupt(t.rx_buf);
  }
  return ret;
}

// One request and its response. Resends until the panda got the request and we got its response,
// or the deadline. Every transfer either sees all of what the panda queued from its first byte, or
// nothing it can mistake for a response. Returns the response length, or a negative SpiError
int PandaSpiHandle::spi_transfer(uint8_t endpoint, uint32_t id, uint8_t *tx_data, uint16_t tx_len, uint8_t *rx_data, uint16_t max_rx_len,
                                double deadline, uint64_t send_deadline_ns, uint64_t *lock_wait_ns) {
  static const auto poll = [] {
    std::array<uint8_t, SPI_BUF_SIZE> p;
    p.fill(SPI_POLL);
    return p;
  }();

  const bool read = rx_data != nullptr;
  const auto kind = endpoint == 0 ? (read ? SpiOperation::CONTROL_READ : SpiOperation::CONTROL_WRITE)
                                  : (read ? SpiOperation::BULK_READ : SpiOperation::BULK_WRITE);
  const unsigned int request = endpoint == 0 && tx_len >= sizeof(ControlPacket_t) ? tx_data[0] : 0;
  LockEx lock(spi_fd, hw_lock, {kind, endpoint, request});
  if (lock_wait_ns != nullptr) {
    *lock_wait_ns += lock.acquired_ns - lock.started_ns;
  }
  // Lock and NACK backoff can consume the remaining lifetime of a CAN event.
  if (send_deadline_ns != 0 && lock.acquired_ns >= send_deadline_ns) {
    return SpiError::SENDCAN_EXPIRED;
  }

  // the response is always read in one transfer of rx_len
  const uint32_t rx_len = sizeof(spi_resp_header) + max_rx_len + SPI_CRC_SIZE;
  const uint32_t req_len = sizeof(header) + tx_len;
  assert(req_len + SPI_CRC_SIZE <= SPI_BUF_SIZE);
  assert(rx_len <= SPI_BUF_SIZE);

  xfer_count++;
  header = {
    .endpoint = endpoint,
    .id = id,
    .tx_len = tx_len,
    .rx_len = (uint16_t)rx_len,
  };

  auto xfer = [&](const uint8_t *tx, uint32_t len) {
    spi_ioc_transfer t = {.tx_buf = (uint64_t)tx, .rx_buf = (uint64_t)rx_buf, .len = len};
    int ret = lltransfer(t);
    if (ret < 0) {
      SPILOG(LOGE, "SPI: transfer failed");
    }
    return ret;
  };

  // when the panda last showed it's there. while it's quiet, we let go of the bus
  double alive = millis_since_boot();
  while (true) {
    // send the request, until the panda was ready for it. it's rebuilt every time,
    // since SPI_ERR_PROB corrupts tx_buf
    memcpy(tx_buf, &header, sizeof(header));
    if (tx_data != NULL) {
      memcpy(tx_buf + sizeof(header), tx_data, tx_len);
    }
    put_crc(tx_buf, req_len);
    // a failed transfer is sent again like any other, keeping the bus, so nothing can run in between
    if (xfer(tx_buf, req_len + SPI_CRC_SIZE) >= 0 && rx_buf[0] == SPI_SLAVE_READY) {
      alive = millis_since_boot();
      // read until the response. if the panda is ready again, it never got the request
      do {
        if (xfer(poll.data(), rx_len) < 0) {
          break;
        }
        if (rx_buf[0] == SPI_SLAVE_READY) {
          alive = millis_since_boot();
          break;
        }

        // a response that got cut off or corrupted isn't one, keep reading
        spi_resp_header resp;
        memcpy(&resp, rx_buf, sizeof(resp));
        if ((resp.status == SPI_ACK || resp.status == SPI_NACK) && resp.len <= max_rx_len && check_crc(rx_buf, sizeof(resp) + resp.len)) {
          // otherwise it's the response to an old request, and we send ours again
          if (resp.id == header.id) {
            if (resp.status == SPI_NACK) {
              return SpiError::NACK;
            }
            if (rx_data != NULL) {
              memcpy(rx_data, rx_buf + sizeof(resp), resp.len);
            }
            return resp.len;
          }
          alive = millis_since_boot();
          break;
        }
      } while (millis_since_boot() < std::min(deadline, alive + SPI_SILENT_TIMEOUT));
    }

    if (millis_since_boot() > deadline) {
      SPILOG(LOGW, "SPI: timed out");
      return SpiError::ACK_TIMEOUT;
    }
    if (millis_since_boot() > alive + SPI_SILENT_TIMEOUT) {
      return SpiError::SILENT;
    }
  }
}
