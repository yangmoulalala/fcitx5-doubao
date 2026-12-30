# fcitx5-doubao Unix Domain Socket IPC Protocol (v1)

## 1. Overview & Socket Topology

`fcitx5-doubao` uses two local Unix domain sockets (`AF_UNIX`, `SOCK_STREAM`) under `$XDG_RUNTIME_DIR/fcitx5-doubao/` (fallback `/tmp/fcitx5-doubao-<uid>/` only when `XDG_RUNTIME_DIR` is unset):

| Socket Path | Server | Client(s) | Purpose |
| :--- | :--- | :--- | :--- |
| `$XDG_RUNTIME_DIR/fcitx5-doubao/backend.sock` | `doubao_backend.py` (Python supervisor driving `ImeService.exe` + `doubao-wine-bridge.exe` + GTK4 UI) | `fcitx5-doubao` addon, `doubao-voice-daemon` | Typing engine events, input-state switches, candidate selection/paging, account/settings/sync UI actions, SAMI voice recording control, heartbeat |
| `$XDG_RUNTIME_DIR/fcitx5-doubao/addon.sock` | `fcitx5-doubao` Fcitx5 addon (`EventLoop::addIOEvent`) | `doubao-voice-daemon`, `doubao_backend.py` | Zero-latency GNOME Wayland cursor HUD (`InputPanel::setAuxUp`) and direct `InputContext::commitString()` voice commits without clipboard or DBus permissions |

### Security Model
- Runtime directory is created with mode `0700` (owner only); socket files are `0600`.
- Both servers verify `SO_PEERCRED` on every accepted connection and reject any peer whose `cred.uid != geteuid()`.
- Password/sensitive input contexts (`CapabilityFlag::Password | CapabilityFlag::Sensitive`) are bypassed locally in the Fcitx5 addon and never transmitted.

---

## 2. Framing & Flat Envelope Format

- **Wire format**: UTF-8 **JSON Lines (NDJSON)** — one compact single-line JSON object terminated by `\n` (`0x0A`).
- **Frame limit**: Maximum `65536` bytes (64 KiB) per line.
- **Canonical flat envelope**: Every message carries `"v": 1`, `"op": "<name>"`, optional `"id": <uint64>` (request/response correlation; `0` or omitted for unsolicited events), and flat top-level fields.

```json
{"v":1,"id":42,"op":"key_event","ctx":"1115d5b749e146eab8a59d8242fd50f3","keysym":110,"keycode":57,"state":0,"is_release":false,"app":"google-chrome.desktop","text":"n"}
```

> **Response correlation**: Servers SHOULD include `"op"` on responses (e.g. `"key_result"`, `"status_result"`, `"input_state"`, `"pong"`, `"ack"`, `"error"`). The addon also resolves responses carrying `"id"` + `"ok"` without `"op"` via its in-flight request table.

---

## 3. Health / Heartbeat

### `ping` -> `pong`
```json
{"v":1,"id":1,"op":"ping","client":"fcitx5-addon","version":"0.1.0"}
{"v":1,"id":1,"op":"pong","ok":true,"server":"doubao-backend","version":"0.1.0","backend_ready":true}
```
- Addon heartbeat interval: `15000 ms`.
- Reconnect backoff: `500 ms -> 1000 ms -> 2000 ms -> 5000 ms` cap.
- **Fail-open safety**: While disconnected, or if a `key_event` exceeds the `500 ms` response timeout, the addon forwards keys directly to the application and never freezes keyboard input.

---

## 4. Typing Channel (`backend.sock`)

`ctx` is the 32-char lowercase hex UUID of the Fcitx5 `InputContext`.

### 4.1 `focus_in` / `focus_out`
```json
{"v":1,"id":2,"op":"focus_in","ctx":"1115d5b749e146eab8a59d8242fd50f3","app":"google-chrome.desktop"}
{"v":1,"id":3,"op":"focus_out","ctx":"1115d5b749e146eab8a59d8242fd50f3"}
```
Response: `ack`.

### 4.2 `key_event`
```json
{
  "v": 1,
  "id": 5,
  "op": "key_event",
  "ctx": "1115d5b749e146eab8a59d8242fd50f3",
  "keysym": 110,
  "keycode": 57,
  "state": 0,
  "is_release": false,
  "app": "google-chrome.desktop",
  "text": "n"
}
```
- `keysym`: XKB / `FcitxKeySym` (`uint32`).
- `keycode`: Hardware X11/Wayland keycode (`Key::code()`).
- `state`: Fcitx5 `KeyStates` bitmask (`Shift=1<<0`, `CapsLock=1<<1`, `Ctrl=1<<2`, `Alt=1<<3`, `NumLock=1<<4`, `Super=1<<6`).
- `app`: `InputContext::program()` (desktop app identifier, e.g., `google-chrome.desktop`, `terminator.desktop`).
- `text`: Optional UTF-8 character from `Key::keySymToUTF8(keysym)` if printable.

### 4.3 `select_candidate`
```json
{"v":1,"id":6,"op":"select_candidate","ctx":"1115d5b749e146eab8a59d8242fd50f3","index":0,"global":false}
```

### 4.4 `page_prev` / `page_next`
```json
{"v":1,"id":7,"op":"page_next","ctx":"1115d5b749e146eab8a59d8242fd50f3"}
{"v":1,"id":8,"op":"page_prev","ctx":"1115d5b749e146eab8a59d8242fd50f3"}
```

### 4.5 `reset`
```json
{"v":1,"id":9,"op":"reset","ctx":"1115d5b749e146eab8a59d8242fd50f3","reason":"client"}
```
- `reason`: `"client" | "deactivate" | "escape" | "focus_out"`.

### 4.6 `key_result` (Response / Unsolicited Update)
Returned for `key_event`, `select_candidate`, `page_prev`, `page_next`, and optionally `reset` (or pushed asynchronously when cloud candidates arrive):

```json
{
  "v": 1,
  "id": 5,
  "op": "key_result",
  "ok": true,
  "ctx": "1115d5b749e146eab8a59d8242fd50f3",
  "consumed": true,
  "commit": "",
  "preedit": "ni'hao",
  "cursor": 6,
  "candidates": ["你好", "拟好", "尼浩"],
  "selection": 0,
  "has_prev": false,
  "has_next": true,
  "aux_up": "",
  "aux_down": "",
  "is_chinese": true
}
```
- `candidates`: May be either an array of UTF-8 strings (`["你好", "拟好"]`) or an array of objects (`[{"index":0,"label":"1","text":"你好","comment":""}]`). The addon accepts both.
- `selection`: 0-based highlighted candidate index on the current page.
- `cursor`: Byte offset into UTF-8 `preedit` (`-1` means end of `preedit`).
- `is_chinese`: Optional boolean; when present, immediately synchronizes the Fcitx5 status-area CN/EN indicator.
- If `consumed == false` for an in-flight `key_event`, the addon forwards the original key via `ic->forwardKey(...)`.

---

## 5. Input State Channel (`backend.sock`)

Maps directly to `ImeService.exe` RPC `SetInputState` / `GetInputState` types:

| `input_type` | Meaning | Values |
| :---: | :--- | :--- |
| `1` | `is_chinese` | `true` = Chinese (中), `false` = English (英) |
| `2` | `is_fullshape` | `true` = Full-width (全角), `false` = Half-width (半角) |
| `3` | `is_traditional` | `true` = Traditional (繁体), `false` = Simplified (简体) |
| `4` | `is_ch_punct` | `true` = Chinese punctuation, `false` = ASCII punctuation |

### 5.1 `set_input_state`
```json
{"v":1,"id":10,"op":"set_input_state","ctx":"1115d5b749e146eab8a59d8242fd50f3","input_type":1,"state":true}
```

### 5.2 `get_input_state`
```json
{"v":1,"id":11,"op":"get_input_state","ctx":"1115d5b749e146eab8a59d8242fd50f3"}
```

### 5.3 `input_state` (Response / Push)
```json
{"v":1,"id":11,"op":"input_state","ok":true,"ctx":"1115d5b749e146eab8a59d8242fd50f3","is_chinese":true,"is_fullshape":false,"is_traditional":false,"is_ch_punct":true}
```

---

## 6. Voice Channel (`addon.sock` and `backend.sock`)

Voice recording is driven by `ImeService.exe` (SAMI ASR over PipeWire via Wine). `doubao-voice-daemon` sends `voice_start`, `voice_stop`, and `voice_cancel` to **both** `backend.sock` (to control `ImeService.exe`) and `addon.sock` (for instant zero-latency Wayland cursor HUD feedback). `doubao_backend.py` streams `voice_partial`, `voice_commit`, `voice_done`, and `voice_error` back via `addon.sock` and/or `backend.sock`.

### 6.1 `voice_start`
```json
{"v":1,"id":100,"op":"voice_start","session_id":"v-1001-1","source":"right_alt","sample_rate":16000,"channels":1,"format":"s16le"}
```
- Addon effect: shows `🎤 正在聆听（松开右Alt上屏，Esc取消）` in `InputPanel::setAuxUp` on active/mostRecent IC (works even when in EN mode).

### 6.2 `voice_partial`
```json
{"v":1,"op":"voice_partial","session_id":"v-1001-1","text":"今天天气真","level":0.42,"duration_ms":1350}
```
- Addon effect: updates `InputPanel::setAuxUp("🎤 " + text)` live at the Wayland text caret.

### 6.3 `voice_stop`
```json
{"v":1,"id":101,"op":"voice_stop","session_id":"v-1001-1","reason":"key_release"}
```
- `reason`: `"key_release" | "menu" | "timeout"`.
- Addon effect: updates `InputPanel::setAuxUp("✨ 豆包识别与整理中...")` and starts a `10 s` failsafe auto-clear timer.

### 6.4 `voice_cancel`
```json
{"v":1,"id":102,"op":"voice_cancel","session_id":"v-1001-1","reason":"escape"}
```
- Triggered by `KEY_ESC` in either `doubao-voice-daemon` (evdev) or Fcitx5 `keyEvent`.
- Addon effect: immediately clears voice `auxUp` without committing.

### 6.5 `voice_commit`
```json
{"v":1,"id":103,"op":"voice_commit","session_id":"v-1001-1","text":"今天天气真不错。"}
```
- Addon effect: clears voice `auxUp` and commits `text` directly via `ic->commitString(text)`.

### 6.6 `voice_done`
```json
{"v":1,"op":"voice_done","session_id":"v-1001-1"}
```
- Addon effect: clears voice `auxUp` cleanly without committing (e.g., empty/silent speech).

### 6.7 `voice_error`
```json
{"v":1,"id":104,"op":"voice_error","session_id":"v-1001-1","code":"mic_unavailable","message":"未检测到可用麦克风"}
```
- Addon effect: displays `🎤 语音错误: <message>` in `auxUp` and auto-clears after `2500 ms`.

---

## 7. Account, Sync & UI Channel (`backend.sock`)

### 7.1 `open_login` / `open_settings`
```json
{"v":1,"id":20,"op":"open_login"}
{"v":1,"id":21,"op":"open_settings"}
```
Response: `ack`. Launches the native GTK4 + WebKitGTK 6.0 login/settings UI via `doubao_backend.py`.

### 7.2 `manual_sync`
```json
{"v":1,"id":22,"op":"manual_sync"}
```
Response (`sync_result` or `ack`):
```json
{"v":1,"id":22,"op":"sync_result","ok":true,"sync_state":"synced","message":"词库同步完成"}
```
- Addon shows a brief non-focus-stealing status notification via `Instance::showCustomInputMethodInformation`.

### 7.3 `get_status` -> `status_result`
```json
{"v":1,"id":23,"op":"get_status"}
{"v":1,"id":23,"op":"status_result","ok":true,"logged_in":true,"username":"alice","user_id":"u_12345","sync_state":"synced","backend_state":"ready","is_chinese":true,"is_fullshape":false,"is_traditional":false,"is_ch_punct":true,"voice_active":false}
```

---

## 8. Common Responses (`ack` / `error`)

```json
{"v":1,"id":20,"op":"ack","ok":true,"message":""}
{"v":1,"id":20,"op":"error","ok":false,"code":"invalid_request","message":"missing field: keysym"}
```
