"""Byte ranges of the hosted PMTiles basemap, cached on disk."""
import math
import re
import time
from dataclasses import dataclass
from pathlib import Path

import requests

from openpilot.common.api import Api
from openpilot.common.hardware import PC
from openpilot.common.hardware.hw import Paths
from openpilot.common.params import Params
from openpilot.selfdrive.navigation.pmtiles import PMTILES, TileFetchError


@dataclass(frozen=True, slots=True)
class TilesConfig:
  cache_bytes: int = 64 * 1024 * 1024
  merge_gap_bytes: int = 256 * 1024  # combine nearby tiles in one range request
  expiry_margin_s: int = 60
  timeout_s: int = 10
  chunk_bytes: int = 65536


TILES = TilesConfig()


class RemoteTiles:
  def __init__(self):
    self.cache = Path(Paths.comma_home() if PC else '/data') / 'navigation' / 'tiles'
    self.cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    self.session = requests.Session()
    self.api = Api(Params().get('DongleId'))
    self.url = ''
    self.expires = 0
    self.etag = None
    self.size = 0
    version = self.cache / 'version'
    try:
      header = self._fetch(0, PMTILES.header_length)  # learns the archive's ETag and size
      if not version.exists() or version.read_text() != f'{self.etag} {self.size}':
        for cached in self.cache.iterdir():  # a new archive has new offsets
          cached.unlink()
        version.write_text(f'{self.etag} {self.size}')
      self._store(0, header)
    except Exception:
      self.close()
      raise

  def _fetch(self, offset: int, length: int) -> bytes:
    stage = 'metadata'
    try:
      if time.time() >= self.expires - TILES.expiry_margin_s:  # noqa: TID251 - SAS expiry is a Unix timestamp
        stage = 'token'
        token = self.api.get_token()
        stage = 'metadata'
        response = self.api.get(f'v1/{self.api.dongle_id}/nav/tiles', access_token=token, timeout=TILES.timeout_s)
        response.raise_for_status()
        metadata = response.json()
        url, expires = metadata['url'], metadata['expires']
        if not isinstance(url, str) or not url.strip() or type(expires) not in (int, float) or not 0 < expires < math.inf:
          raise TileFetchError(stage, 'invalid_response')
        self.url, self.expires = url, expires
      stage = 'range'
      headers = {'Range': f'bytes={offset}-{offset + length - 1}', 'Accept-Encoding': 'identity'}
      if self.etag is not None:
        headers['If-Match'] = self.etag
      with self.session.get(self.url, headers=headers, timeout=TILES.timeout_s, stream=True) as response:
        if response.status_code != 412:  # A changed ETag needs a new archive reader.
          response.raise_for_status()
        if response.status_code != 206:
          raise OSError(f'Map tile range request failed ({response.status_code})')
        match = re.fullmatch(r'bytes (\d+)-(\d+)/(\d+)', response.headers.get('Content-Range', ''))
        if match is None or tuple(map(int, match.groups()[:2])) != (offset, offset + length - 1):
          raise OSError('Invalid map tile range response')
        size = int(match[3])
        etag = response.headers.get('ETag')
        if not etag or (self.etag is not None and (etag != self.etag or size != self.size)):
          raise OSError('Map archive changed during read')
        data = bytearray()
        for chunk in response.iter_content(chunk_size=min(length + 1, TILES.chunk_bytes)):
          data.extend(chunk)
          if len(data) > length:
            raise OSError('Oversized map tile range response')
        if len(data) != length:
          raise OSError('Truncated map tile range response')
        self.size, self.etag = size, etag
        return bytes(data)
    except requests.HTTPError as error:
      status = error.response.status_code if error.response is not None else None
      raise TileFetchError(stage, 'http', status) from None
    except requests.Timeout:
      raise TileFetchError(stage, 'timeout') from None
    except requests.exceptions.SSLError:
      raise TileFetchError(stage, 'tls') from None
    except requests.ConnectionError:
      raise TileFetchError(stage, 'connection') from None
    except (requests.RequestException, ValueError, KeyError, TypeError, RuntimeError):
      raise TileFetchError(stage, 'unavailable' if stage == 'token' else 'invalid_response') from None

  def _store(self, offset: int, data: bytes):
    (self.cache / f'{offset}-{len(data)}').write_bytes(data)

  def _trim(self):
    files = [(cached.stat().st_mtime, cached.stat().st_size, cached) for cached in self.cache.iterdir() if re.fullmatch(r'\d+-\d+', cached.name)]
    size = sum(cached_size for _, cached_size, _ in files)
    for _, cached_size, cached in sorted(files):
      if size <= TILES.cache_bytes:
        break
      cached.unlink(missing_ok=True)
      size -= cached_size

  def read(self, offset: int, length: int) -> bytes:
    try:
      data = (self.cache / f'{offset}-{length}').read_bytes()
      if len(data) == length:
        return data
    except FileNotFoundError:
      pass
    data = self._fetch(offset, length)
    self._store(offset, data)
    self._trim()
    return data

  def prefetch(self, ranges):
    """Cache (offset, length) ranges ahead of reads, fetching neighboring ones in a single request."""
    missing = sorted((offset, length) for offset, length in set(ranges) if not (self.cache / f'{offset}-{length}').exists())
    if not missing:
      return
    groups = [[missing[0]]]
    for offset, length in missing[1:]:
      last_offset, last_length = groups[-1][-1]
      if offset - (last_offset + last_length) <= TILES.merge_gap_bytes:
        groups[-1].append((offset, length))
      else:
        groups.append([(offset, length)])
    for group in groups:
      start, end = group[0][0], group[-1][0] + group[-1][1]
      data = self._fetch(start, end - start)
      for offset, length in group:
        self._store(offset, data[offset - start:offset - start + length])
    self._trim()

  def close(self):
    self.session.close()
