from dataclasses import dataclass

from nicegui import ui


def _drives_html(korean: bool) -> str:
  title = '저장된 주행영상' if korean else 'Saved drive videos'
  description = (
    '기기에 저장된 전방 주행영상(qcamera)을 재생합니다. 주행과 구간을 선택한 후 재생을 누르세요. '
    + '구간이 끝나면 같은 주행의 다음 재생 가능한 구간으로 이어집니다. 녹화 중인 구간은 완료 후 새로고침하세요.' if korean else
    'Select a drive and segment, then press Play to watch the front camera recording (qcamera). '
    + 'Playback continues with the next available segment of the same drive. Press Refresh after recording finishes.'
  )
  return f'''
  <section id="dashboard-drives" lang="{'ko' if korean else 'en'}" aria-label="{title}">
    <p class="section-title">{title}</p>
    <p class="drives-description">{description}</p>
    <div class="drives-selectors">
      <label>{'주행 (날짜 · 이름 · 구간 수)' if korean else 'Drive (date · name · segments)'}
        <select id="dashboard-drives-route" disabled aria-label="{'주행 선택' if korean else 'Select drive'}"></select></label>
      <label>{'구간' if korean else 'Segment'}
        <select id="dashboard-drives-segment" disabled aria-label="{'구간 선택' if korean else 'Select segment'}"></select></label>
    </div>
    <div class="drives-controls">
      <button id="dashboard-drives-refresh" type="button" class="custom-btn btn-drives-refresh">{'새로고침' if korean else 'REFRESH'}</button>
      <button id="dashboard-drives-play" type="button" class="custom-btn btn-play" disabled>{'재생' if korean else 'PLAY'}</button>
      <button id="dashboard-drives-stop" type="button" class="custom-btn btn-stop">{'중지' if korean else 'STOP'}</button>
    </div>
    <p id="dashboard-drives-warning" hidden></p>
    <p id="dashboard-drives-status" role="status" aria-live="polite">{'주행영상 목록을 불러오는 중입니다.' if korean else 'Loading drives...'}</p>
    <video id="dashboard-drives-video" controls playsinline preload="metadata" aria-label="{'주행영상 재생' if korean else 'Drive video'}"></video>
  </section>
'''


@dataclass(frozen=True, slots=True)
class DrivesConfig:
  init_delay_s: float = 0.1
  init_javascript: str = r'''
  (async () => {
    const initGeneration = (window.dashboardDrivesInit || 0) + 1;
    window.dashboardDrivesInit = initGeneration;
    // Quasar mounts tab content lazily, after the tab-change event arrives.
    let root;
    for (let attempt = 0; attempt < 60; attempt++) {
      if (window.dashboardDrivesInit !== initGeneration) return;
      root = document.getElementById('dashboard-drives');
      if (root) break;
      await new Promise(resolve => setTimeout(resolve, 50));
    }
    if (!root || window.dashboardDrivesInit !== initGeneration) return;
    if (window.dashboardDrives?.root === root) {
      window.dashboardDrives.refresh();
      return;
    }
    window.dashboardDrives?.dispose();
    const korean = root.lang === 'ko';
    const playing = index => korean ? `${index}번 구간 재생 중` : `Playing segment ${index}`;
    const element = name => root.querySelector(`#dashboard-drives-${name}`);
    const routeSelect = element('route'), segmentSelect = element('segment'), video = element('video');
    const playButton = element('play'), status = element('status'), warning = element('warning');
    let routes = [], generation = 0, controller = null, loading = false, preparing = false, activeName = null;
    const listeners = [];
    const listen = (target, name, callback) => {
      target.addEventListener(name, callback);
      listeners.push(() => target.removeEventListener(name, callback));
    };
    const selectedRoute = () => routes.find(route => route.name === routeSelect.value);
    const selectedSegment = () => selectedRoute()?.segments.find(segment => segment.name === segmentSelect.value);
    const message = (text, error = false) => {
      status.textContent = text;
      status.dataset.state = error ? 'error' : 'ready';
    };
    const updateControls = () => {
      routeSelect.disabled = loading || !routes.length;
      segmentSelect.disabled = loading || !selectedRoute()?.segments.some(segment => !segment.recording);
      playButton.disabled = loading || preparing || !selectedSegment() || selectedSegment().recording;
    };
    const stop = (text = korean ? '재생을 중지했습니다.' : 'Playback stopped.') => {
      generation++;
      controller?.abort();
      controller = null;
      loading = preparing = false;
      activeName = null;
      video.pause();
      video.removeAttribute('src');
      video.load();
      updateControls();
      if (text !== null) message(text);
    };
    const request = () => {
      const id = ++generation;
      controller = new AbortController();
      return {signal: controller.signal, current: () => generation === id && root.isConnected};
    };
    const getJson = async (url, pending) => {
      const response = await fetch(url, {signal: pending.signal, cache: 'no-store'});
      const data = await response.json();
      if (!response.ok) {
        throw new Error(data.error || (korean ? `요청에 실패했습니다. (HTTP ${response.status})` : `Request failed (HTTP ${response.status}).`));
      }
      return data;
    };
    const fillSegments = preferred => {
      segmentSelect.replaceChildren();
      for (const segment of selectedRoute()?.segments || []) {
        // Option text is escaped by the DOM, including names supplied by the device.
        const label = korean ? `${segment.index}번 구간` : `Segment ${segment.index}`;
        const recording = korean ? ' · 녹화 중' : ' · recording';
        const option = new Option(label + (segment.recording ? recording : ''), segment.name);
        option.disabled = segment.recording;
        segmentSelect.add(option);
      }
      const available = selectedRoute()?.segments.filter(segment => !segment.recording) || [];
      segmentSelect.value = available.find(segment => segment.name === preferred)?.name || available[0]?.name || '';
      updateControls();
    };
    const ready = () => {
      if (!routes.length) message(korean ? '저장된 주행영상이 없습니다.' : 'No saved drive videos.');
      else if (selectedSegment()) message(korean ? '구간을 선택한 후 재생을 누르세요.' : 'Select a segment and press Play.');
      else message(korean ? '이 주행의 영상은 녹화 중입니다. 완료 후 새로고침하세요.' : 'Recording in progress. Press Refresh when it finishes.');
    };
    const refresh = async () => {
      const previousRoute = routeSelect.value, previousSegment = segmentSelect.value;
      stop(null);
      const pending = request();
      loading = true;
      updateControls();
      message(korean ? '주행영상 목록을 불러오는 중입니다.' : 'Loading drives...');
      try {
        const data = await getJson('/api/drives', pending);
        if (!pending.current()) return;
        routes = data.routes.map(route => ({...route, segments: [...route.segments].sort((a, b) => a.index - b.index)}));
        routeSelect.replaceChildren();
        for (const route of routes) {
          const date = new Date(route.modified * 1000).toLocaleString(korean ? 'ko-KR' : 'en-US', {hour12: false});
          const count = route.segments.length;
          const segments = korean ? `${count}개 구간` : `${count} segment${count === 1 ? '' : 's'}`;
          routeSelect.add(new Option(`${date} · ${route.name} (${segments})`, route.name));
        }
        routeSelect.value = routes.find(route => route.name === previousRoute)?.name || routes[0]?.name || '';
        loading = false;
        fillSegments(previousSegment);
        warning.hidden = data.ffmpeg_available !== false;
        warning.textContent = warning.hidden ? '' : korean ? '기기에 ffmpeg가 없어 TS 영상을 준비할 수 없습니다. MP4 영상은 재생할 수 있습니다.'
          : 'This device needs ffmpeg to prepare TS videos. MP4 videos can still play.';
        ready();
      } catch (error) {
        if (!pending.current()) return;
        loading = false;
        updateControls();
        message(korean ? `목록을 불러오지 못했습니다: ${error.message}` : `Could not load drives: ${error.message}`, true);
      }
    };
    const play = async () => {
      const segment = selectedSegment();
      if (!segment || segment.recording) return;
      stop(null);
      const pending = request();
      preparing = true;
      updateControls();
      message(korean ? `${segment.index}번 구간을 준비하는 중입니다. 처음 재생할 때는 잠시 걸릴 수 있습니다.`
        : `Preparing segment ${segment.index}. The first playback may take a moment.`);
      try {
        const data = await getJson(`/api/drives/prepare/${encodeURIComponent(segment.name)}`, pending);
        if (!pending.current()) return;
        const source = new URL(data.url, window.location.href);
        if (source.origin !== window.location.origin || !source.pathname.startsWith('/api/drives/video/')) {
          throw new Error(korean ? '영상 주소가 올바르지 않습니다.' : 'Invalid video URL.');
        }
        activeName = segment.name;
        video.src = source.href;
        preparing = false;
        updateControls();
        await video.play();
        if (pending.current()) message(playing(segment.index));
      } catch (error) {
        if (!pending.current()) return;
        if (error.name === 'NotAllowedError') {
          message(korean ? '영상의 재생 버튼을 눌러 재생하세요.' : 'Press Play on the video to start playback.');
        } else {
          stop(null);
          message(korean ? `영상을 재생하지 못했습니다: ${error.message}` : `Could not play the video: ${error.message}`, true);
        }
      }
    };
    const session = {root, stop, refresh, dispose: () => {
      stop(null);
      listeners.forEach(remove => remove());
    }};
    window.dashboardDrives = session;
    listen(element('refresh'), 'click', refresh);
    listen(playButton, 'click', play);
    listen(element('stop'), 'click', () => stop());
    listen(routeSelect, 'change', () => { stop(null); fillSegments(); ready(); });
    listen(segmentSelect, 'change', () => { stop(null); ready(); });
    listen(video, 'ended', () => {
      if (!activeName || selectedSegment()?.name !== activeName) return;
      const next = selectedRoute().segments.find(segment => segment.index > selectedSegment().index && !segment.recording);
      if (next) {
        segmentSelect.value = next.name;
        play();
      } else {
        message(korean ? '이 주행의 마지막 재생 가능한 구간입니다.' : 'This is the last available segment of this drive.');
      }
    });
    listen(video, 'playing', () => { if (activeName) message(playing(selectedSegment().index)); });
    listen(video, 'error', () => {
      if (!activeName) return;
      const code = video.error?.code;
      stop(null);
      if (code === 4) {
        message(korean ? '브라우저가 이 영상 형식을 지원하지 않습니다. 다른 브라우저에서 재생해 보세요.'
          : 'This browser does not support the video format. Try a different browser.', true);
      } else {
        message(korean ? '영상을 불러오지 못했습니다. 연결 상태를 확인하고 목록을 새로고침하세요.'
          : 'Could not load the video. Check your connection and press Refresh.', true);
      }
    });
    for (const name of ['pagehide', 'popstate', 'beforeunload']) listen(window, name, () => stop());
    await refresh();
  })();
'''
  stop_javascript: str = '''
  window.dashboardDrivesInit = (window.dashboardDrivesInit || 0) + 1;
  window.dashboardDrives?.stop();
'''


DRIVES = DrivesConfig()


def render_tab_drives(tabs, language):
  ui.html().classes('drives-panel').bind_content_from(language, 'korean', _drives_html)

  def initialize():
    if tabs.value == 'DRIVES':
      ui.run_javascript(DRIVES.init_javascript)
    else:
      ui.run_javascript(DRIVES.stop_javascript)

  tabs.on_value_change(lambda _event: initialize())
  ui.timer(DRIVES.init_delay_s, initialize, once=True)
