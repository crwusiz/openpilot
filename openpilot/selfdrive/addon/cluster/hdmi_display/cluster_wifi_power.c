// A short-lived C4 helper for the active video connection. No saved settings.
// stdin is the local IPv4 address (four bytes), then a pipe held by the server.
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/genetlink.h>
#include <linux/nl80211.h>
#include <net/if.h>
#include <poll.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <sys/file.h>
#include <sys/ioctl.h>
#include <sys/socket.h>
#include <sys/time.h>
#include <unistd.h>

static volatile sig_atomic_t stopping;
static void stop(int sig) {
  (void)sig;
  stopping = 1;
}

struct request {
  struct nlmsghdr header;
  struct genlmsghdr cmd;
  unsigned char attrs[32];
};

static void add(struct request *req, uint16_t type, const void *value, uint16_t size) {
  struct nlattr attr = {.nla_len = NLA_HDRLEN + size, .nla_type = type};
  unsigned char *dst = (unsigned char *)req + req->header.nlmsg_len;
  memcpy(dst, &attr, sizeof(attr));
  memcpy(dst + NLA_HDRLEN, value, size);
  req->header.nlmsg_len += NLA_ALIGN(attr.nla_len);
}

// Only fixed, single-reply requests to the kernel. Never trigger a scan.
static int query(int fd, int family, int cmd, uint32_t index, uint32_t power, int field) {
  static uint32_t seq;
  struct request req = {
    .header = {.nlmsg_len = NLMSG_HDRLEN + GENL_HDRLEN, .nlmsg_type = family, .nlmsg_seq = ++seq,
               .nlmsg_flags = NLM_F_REQUEST | (field ? 0 : NLM_F_ACK)},
    .cmd = {.cmd = cmd, .version = 1},
  };
  if (family == GENL_ID_CTRL) {
    add(&req, CTRL_ATTR_FAMILY_NAME, NL80211_GENL_NAME, sizeof(NL80211_GENL_NAME));
  } else {
    add(&req, NL80211_ATTR_IFINDEX, &index, sizeof(index));
    if (!field) add(&req, NL80211_ATTR_PS_STATE, &power, sizeof(power));
  }
  struct sockaddr_nl kernel = {.nl_family = AF_NETLINK};
  if (sendto(fd, &req, req.header.nlmsg_len, 0, (struct sockaddr *)&kernel, sizeof(kernel)) < 0) return -errno;
  union { struct nlmsghdr header; unsigned char buf[8192]; } reply;
  socklen_t len = sizeof(kernel);
  ssize_t n = recvfrom(fd, &reply, sizeof(reply), 0, (struct sockaddr *)&kernel, &len);
  if (n < 0) return -errno;
  if (kernel.nl_pid || !NLMSG_OK(&reply.header, n) || reply.header.nlmsg_seq != seq) return -EPROTO;
  if (reply.header.nlmsg_type == NLMSG_ERROR && reply.header.nlmsg_len >= NLMSG_HDRLEN + sizeof(int)) {
    int error;
    memcpy(&error, NLMSG_DATA(&reply.header), sizeof(error));
    return error || !field ? error : -EPROTO;
  }
  if (reply.header.nlmsg_type != family || !field) return -EPROTO;
  size_t pos = NLMSG_HDRLEN + GENL_HDRLEN;
  while (pos + NLA_HDRLEN <= reply.header.nlmsg_len) {
    struct nlattr attr;
    memcpy(&attr, reply.buf + pos, sizeof(attr));
    if (attr.nla_len < NLA_HDRLEN || pos + attr.nla_len > reply.header.nlmsg_len) return -EPROTO;
    if (attr.nla_type == field) {
      size_t size = family == GENL_ID_CTRL ? sizeof(uint16_t) : sizeof(uint32_t);
      uint32_t value = 0;
      if (attr.nla_len != NLA_HDRLEN + size) return -EPROTO;
      memcpy(&value, reply.buf + pos + NLA_HDRLEN, size);
      return (int)value;
    }
    pos += NLA_ALIGN(attr.nla_len);
  }
  return -ENODATA;
}

static int owns_address(uint32_t index, struct in_addr local) {
  if (!index || if_nametoindex("wlan0") != index) return 0;
  struct ifreq iface = {.ifr_name = "wlan0"};
  int fd = socket(AF_INET, SOCK_DGRAM | SOCK_CLOEXEC, 0);
  if (fd < 0) return 0;
  int ok = ioctl(fd, SIOCGIFADDR, &iface) == 0 && ((struct sockaddr_in *)&iface.ifr_addr)->sin_addr.s_addr == local.s_addr;
  close(fd);
  return ok;
}

int main(void) {
  struct in_addr local;
  struct pollfd input = {.fd = STDIN_FILENO, .events = POLLIN};
  if (access("/AGNOS", F_OK) || poll(&input, 1, 2000) != 1 || read(STDIN_FILENO, &local, sizeof(local)) != sizeof(local)) return 1;
  uint32_t index = if_nametoindex("wlan0");
  if (!owns_address(index, local)) return 2;
  int lock = open("/proc/self/exe", O_RDONLY | O_CLOEXEC);
  if (lock < 0 || flock(lock, LOCK_EX | LOCK_NB)) return 3;
  int fd = socket(AF_NETLINK, SOCK_RAW | SOCK_CLOEXEC, NETLINK_GENERIC);
  struct timeval timeout = {.tv_usec = 300000};
  if (fd < 0 || setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout)) ||
      setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &timeout, sizeof(timeout))) return 4;
  int family = query(fd, GENL_ID_CTRL, CTRL_CMD_GETFAMILY, 0, 0, CTRL_ATTR_FAMILY_ID);
  if (family < GENL_MIN_ID || family > GENL_MAX_ID) return 5;
  int mode = query(fd, family, NL80211_CMD_GET_INTERFACE, index, 0, NL80211_ATTR_IFTYPE);
  if (mode != NL80211_IFTYPE_STATION) return 6;
  int original = query(fd, family, NL80211_CMD_GET_POWER_SAVE, index, 0, NL80211_ATTR_PS_STATE);
  if (original == NL80211_PS_DISABLED) {
    puts("already_off");
    return 0;
  }
  if (original != NL80211_PS_ENABLED) return 7;

  struct sigaction action = {.sa_handler = stop};
  sigaction(SIGTERM, &action, NULL);
  sigaction(SIGINT, &action, NULL);
  sigaction(SIGHUP, &action, NULL);
  signal(SIGPIPE, SIG_IGN);
  if (stopping || poll(&input, 1, 0) != 0 || !owns_address(index, local)) return 8;
  int result = query(fd, family, NL80211_CMD_SET_POWER_SAVE, index, NL80211_PS_DISABLED, 0);
  if (result == -EPERM || result == -EACCES) return 77;
  // Even a missing acknowledgement can mean the driver applied the request.
  int current = query(fd, family, NL80211_CMD_GET_POWER_SAVE, index, 0, NL80211_ATTR_PS_STATE);
  if (current == NL80211_PS_ENABLED) return 9;
  if (current == NL80211_PS_DISABLED) {
    puts("disabled");
    fflush(stdout);
    while (!stopping && poll(&input, 1, 1000) == 0) {}
  }

  if (!owns_address(index, local) ||
      query(fd, family, NL80211_CMD_GET_INTERFACE, index, 0, NL80211_ATTR_IFTYPE) != NL80211_IFTYPE_STATION) return 10;
  if (query(fd, family, NL80211_CMD_SET_POWER_SAVE, index, original, 0) ||
      query(fd, family, NL80211_CMD_GET_POWER_SAVE, index, 0, NL80211_ATTR_PS_STATE) != original) return 11;
  puts("restored");
  return current == NL80211_PS_DISABLED ? 0 : 12;
}
