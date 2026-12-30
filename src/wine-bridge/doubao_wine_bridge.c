/*
 * doubao_wine_bridge.c — Pure MinGW-w64 x64 bridge between Linux fcitx5-doubao
 * supervisor and Windows Doubao IME (ImeService.exe + doubaoime-rpc-new.dll +
 * DoubaoIme.Settings.NativeRuntime.dll) running inside Wine 11.0.
 *
 * Transport: Binary-safe UTF-8 NDJSON over stdin/stdout (one JSON object per '\n').
 */

#define _CRT_SECURE_NO_WARNINGS
#define UNICODE
#define _UNICODE
#define WIN32_LEAN_AND_MEAN

#include <windows.h>
#include <fcntl.h>
#include <io.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

/* --------------------------------------------------------------------------
 * Doubao IME Constants & DLL Function Prototypes (ABI_SPECS.md verified)
 * -------------------------------------------------------------------------- */

#define OIME_PIPE_ADDR     "\\\\.\\pipe\\ObricIme\\oime-server"
#define SETTINGS_PIPE_ADDR "\\\\.\\pipe\\DoubaoIme\\settings-rpc"

#define OIME_MOD_CTRL   (1u << 10)  /* 0x0400 */
#define OIME_MOD_ALT    (1u << 11)  /* 0x0800 */
#define OIME_MOD_SHIFT  (1u << 12)  /* 0x1000 */
#define OIME_MOD_CAPS   (1u << 13)  /* 0x2000 */

/* Fcitx5 KeyState bitmask (docs/IPC_PROTOCOL.md) */
#define FCITX_STATE_SHIFT (1u << 0)
#define FCITX_STATE_CAPS  (1u << 1)
#define FCITX_STATE_CTRL  (1u << 2)
#define FCITX_STATE_ALT   (1u << 3)

/* Voice SimpleMessage opcodes */
#define MSG_CONTEXT_FLUSH  0x3ec
#define MSG_VOICE_STATE    0x3ee
#define MSG_VOICE_START    0x3ef
#define MSG_VOICE_STOP     0x3f0
#define MSG_VOICE_WAVE     0x3f4
#define MSG_VOICE_CANCEL   0x3f5
#define MSG_VOICE_STOPFAST 0x3f6
#define MSG_SYNC_CN_EN     0x3f8
#define MSG_HANDSHAKE      0x3f9

#define ACCOUNT_STORE_BUF_CAP (4u * 1024u * 1024u) /* Must be >= 0x400000 */
#define MAX_LINE_BYTES        (256 * 1024)
#define MAX_CANDS             128
#define DEFAULT_PAGE_SIZE     5

typedef void*   (*fn_CreateRpcClient)(const char*);
typedef void    (*fn_DestroyRpcClient)(void*);
typedef void    (*fn_EnsureServerRunning)(void);
typedef void    (*fn_FocusIn)(const char*, const char*);
typedef int32_t (*fn_FocusInEx)(const char*, const char*, uint64_t);
typedef void    (*fn_FocusOut)(const char*);
typedef void    (*fn_DeActivate)(const char*);
typedef int32_t (*fn_KeyDown)(const char*, int32_t, uint64_t, const char*);
typedef int32_t (*fn_KeyUp)(const char*, int32_t);
typedef void    (*fn_SetUIElementShowState)(const char*, int32_t);
typedef int32_t (*fn_GetInputState)(const char*, int32_t, int32_t*);
typedef int32_t (*fn_GetCommitTextUtf8)(const char*, char*, int32_t);
typedef int32_t (*fn_GetCompTextUtf8)(const char*, char*, int32_t, int32_t*);
typedef int32_t (*fn_GetCandidateListUtf8)(const char*, char*, int32_t, int32_t*, int32_t*, int32_t*);
typedef int32_t (*fn_SimpleMessage)(const char*, int32_t, int32_t, int32_t);
typedef int32_t (*fn_SimpleMessageEx)(const char*, int32_t, int32_t, int32_t, const char*);
typedef int32_t (*fn_PeekVoiceCommitUtf8)(const char*, uint64_t*, char*, int32_t);
typedef int32_t (*fn_AckVoiceCommit)(const char*, uint64_t, int32_t);

/* RpcClient vtable POD slots */
typedef uint8_t (*vfn_SendHeart)(void*);
typedef uint8_t (*vfn_Activate)(void*);
typedef uint8_t (*vfn_ReloadConfig)(void*, int32_t);
typedef uint8_t (*vfn_SetInputState)(void*, int32_t, uint8_t);

/* DoubaoIme.Settings.NativeRuntime.dll exports */
typedef int32_t (*fn_store_open)(const void*, void**);
typedef int32_t (*fn_store_execute)(void*, const char*, uint32_t, char*, uint32_t, uint32_t*);
typedef void    (*fn_store_close)(void*);
typedef int32_t (*fn_init_applog)(void);
typedef int32_t (*fn_get_device_id)(char*, int32_t);
typedef int32_t (*fn_get_account_config)(int32_t, char*, int32_t);
typedef int32_t (*fn_bdms_status)(void);

/* --------------------------------------------------------------------------
 * Global State
 * -------------------------------------------------------------------------- */

static CRITICAL_SECTION g_stdout_lock;
static CRITICAL_SECTION g_rpc_lock;
static volatile LONG    g_running = 1;

/* GUI foreground anchor window (required by ImeService voice admission) */
static HWND   g_hwnd = NULL;
static HANDLE g_hwnd_ready_evt = NULL;
static HANDLE g_gui_thread = NULL;

/* RPC DLL handles & pointers */
static HMODULE g_hRpc = NULL;
static void*   g_rpcClient = NULL;
static fn_CreateRpcClient        pCreateRpcClient = NULL;
static fn_DestroyRpcClient       pDestroyRpcClient = NULL;
static fn_EnsureServerRunning    pEnsureServerRunning = NULL;
static fn_FocusIn                pFocusIn = NULL;
static fn_FocusInEx              pFocusInEx = NULL;
static fn_FocusOut               pFocusOut = NULL;
static fn_DeActivate             pDeActivate = NULL;
static fn_KeyDown                pKeyDown = NULL;
static fn_KeyUp                  pKeyUp = NULL;
static fn_SetUIElementShowState  pSetUIElementShowState = NULL;
static fn_GetInputState          pGetInputState = NULL;
static fn_GetCommitTextUtf8      pGetCommitTextUtf8 = NULL;
static fn_GetCompTextUtf8        pGetCompTextUtf8 = NULL;
static fn_GetCandidateListUtf8   pGetCandidateListUtf8 = NULL;
static fn_SimpleMessage          pSimpleMessage = NULL;
static fn_SimpleMessageEx        pSimpleMessageEx = NULL;
static fn_PeekVoiceCommitUtf8    pPeekVoiceCommitUtf8 = NULL;
static fn_AckVoiceCommit         pAckVoiceCommit = NULL;

/* NativeRuntime DLL pointers (optional) */
static HMODULE               g_hNative = NULL;
static fn_store_open         pStoreOpen = NULL;
static fn_store_execute      pStoreExecute = NULL;
static fn_store_close        pStoreClose = NULL;
static fn_init_applog        pInitApplog = NULL;
static fn_get_device_id      pTryGetDeviceId = NULL;
static fn_get_device_id      pGetDeviceId = NULL;
static fn_get_account_config pGetAccountConfig = NULL;
static fn_bdms_status        pBdmsStatus = NULL;
static char*                 g_store_buf = NULL;
static bool                  g_applog_inited = false;
static wchar_t               g_version_dir[MAX_PATH * 2] = {0};

/* Typing pagination state (SetUIElementShowState(0) fast UI-less mode) */
static int  g_page_size = DEFAULT_PAGE_SIZE;
static int  g_page = 0;
static char g_last_preedit[1024] = {0};
static char g_current_app[256] = "fcitx5-doubao.exe";

/* Voice polling state */
static HANDLE   g_voice_wake_evt = NULL;
static HANDLE   g_voice_thread = NULL;
static bool     g_voice_active = false;
static bool     g_voice_stopping = false;
static bool     g_voice_committed = false;
static uint64_t g_voice_start_ms = 0;
static uint64_t g_voice_stop_ms = 0;
static char     g_voice_session_id[128] = {0};
static char     g_voice_last_partial[4096] = {0};

/* --------------------------------------------------------------------------
 * Dynamic String Builder & JSON Helpers
 * -------------------------------------------------------------------------- */

typedef struct {
    char*  data;
    size_t len;
    size_t cap;
} StrBuf;

static void sb_init(StrBuf* sb, size_t initial_cap) {
    sb->cap = initial_cap < 256 ? 256 : initial_cap;
    sb->data = (char*)malloc(sb->cap);
    sb->len = 0;
    if (sb->data) sb->data[0] = '\0';
}

static void sb_free(StrBuf* sb) {
    free(sb->data);
    sb->data = NULL;
    sb->len = sb->cap = 0;
}

static void sb_reserve(StrBuf* sb, size_t extra) {
    if (!sb->data) return;
    if (sb->len + extra + 1 <= sb->cap) return;
    size_t ncap = sb->cap * 2;
    while (ncap < sb->len + extra + 1) ncap *= 2;
    char* nd = (char*)realloc(sb->data, ncap);
    if (!nd) return;
    sb->data = nd;
    sb->cap = ncap;
}

static void sb_append_n(StrBuf* sb, const char* s, size_t n) {
    if (!sb->data || !s || n == 0) return;
    sb_reserve(sb, n);
    memcpy(sb->data + sb->len, s, n);
    sb->len += n;
    sb->data[sb->len] = '\0';
}

static void sb_append(StrBuf* sb, const char* s) {
    if (s) sb_append_n(sb, s, strlen(s));
}

static void sb_append_char(StrBuf* sb, char c) {
    sb_reserve(sb, 1);
    if (!sb->data) return;
    sb->data[sb->len++] = c;
    sb->data[sb->len] = '\0';
}

static void sb_append_int64(StrBuf* sb, int64_t v) {
    char tmp[32];
    int n = snprintf(tmp, sizeof(tmp), "%lld", (long long)v);
    if (n > 0) sb_append_n(sb, tmp, (size_t)n);
}

static void sb_append_uint64(StrBuf* sb, uint64_t v) {
    char tmp[32];
    int n = snprintf(tmp, sizeof(tmp), "%llu", (unsigned long long)v);
    if (n > 0) sb_append_n(sb, tmp, (size_t)n);
}

static void sb_append_json_str_n(StrBuf* sb, const char* s, size_t n) {
    sb_append_char(sb, '"');
    if (s) {
        for (size_t i = 0; i < n; i++) {
            unsigned char c = (unsigned char)s[i];
            switch (c) {
                case '"':  sb_append_n(sb, "\\\"", 2); break;
                case '\\': sb_append_n(sb, "\\\\", 2); break;
                case '\b': sb_append_n(sb, "\\b", 2);  break;
                case '\f': sb_append_n(sb, "\\f", 2);  break;
                case '\n': sb_append_n(sb, "\\n", 2);  break;
                case '\r': sb_append_n(sb, "\\r", 2);  break;
                case '\t': sb_append_n(sb, "\\t", 2);  break;
                default:
                    if (c < 0x20) {
                        char esc[8];
                        snprintf(esc, sizeof(esc), "\\u%04x", (unsigned)c);
                        sb_append_n(sb, esc, 6);
                    } else {
                        sb_append_char(sb, (char)c);
                    }
                    break;
            }
        }
    }
    sb_append_char(sb, '"');
}

static void sb_append_json_str(StrBuf* sb, const char* s) {
    sb_append_json_str_n(sb, s ? s : "", s ? strlen(s) : 0);
}

static void emit_line(const char* json_line, size_t len) {
    EnterCriticalSection(&g_stdout_lock);
    fwrite(json_line, 1, len, stdout);
    fputc('\n', stdout);
    fflush(stdout);
    LeaveCriticalSection(&g_stdout_lock);
}

/* --------------------------------------------------------------------------
 * Minimal Top-Level JSON Field Extractor (handles nested objects/arrays/escapes)
 * -------------------------------------------------------------------------- */

static const char* skip_ws(const char* p) {
    while (*p == ' ' || *p == '\t' || *p == '\r' || *p == '\n') p++;
    return p;
}

static const char* skip_json_value(const char* p);

static const char* skip_json_string(const char* p) {
    if (*p != '"') return p;
    p++;
    while (*p) {
        if (*p == '\\' && p[1]) {
            p += 2;
        } else if (*p == '"') {
            return p + 1;
        } else {
            p++;
        }
    }
    return p;
}

static const char* skip_json_value(const char* p) {
    p = skip_ws(p);
    if (*p == '"') return skip_json_string(p);
    if (*p == '{' || *p == '[') {
        char close_ch = (*p == '{') ? '}' : ']';
        int depth = 1;
        p++;
        while (*p && depth > 0) {
            if (*p == '"') {
                p = skip_json_string(p);
            } else {
                if (*p == '{' || *p == '[') depth++;
                else if (*p == '}' || *p == ']') depth--;
                p++;
            }
        }
        (void)close_ch;
        return p;
    }
    while (*p && *p != ',' && *p != '}' && *p != ']' &&
           *p != ' ' && *p != '\t' && *p != '\r' && *p != '\n') {
        p++;
    }
    return p;
}

/* Find top-level key inside a JSON object string. Returns pointer to value start/end. */
static bool json_find_key(const char* json, const char* key,
                          const char** val_start, const char** val_end) {
    const char* p = skip_ws(json);
    if (*p != '{') return false;
    p++;
    size_t klen = strlen(key);
    while (*p) {
        p = skip_ws(p);
        if (*p == '}') return false;
        if (*p == ',') { p++; continue; }
        if (*p != '"') return false;
        const char* ks = p + 1;
        const char* ke = skip_json_string(p);
        if (ke <= ks || ke[-1] != '"') return false;
        size_t cur_klen = (size_t)((ke - 1) - ks);
        p = skip_ws(ke);
        if (*p != ':') return false;
        p = skip_ws(p + 1);
        const char* vs = p;
        const char* ve = skip_json_value(p);
        if (cur_klen == klen && memcmp(ks, key, klen) == 0) {
            *val_start = vs;
            *val_end = ve;
            return true;
        }
        p = ve;
    }
    return false;
}

static bool json_unescape_string(const char* vs, const char* ve, char* out, size_t out_cap) {
    if (!out || out_cap == 0) return false;
    out[0] = '\0';
    if (ve - vs < 2 || vs[0] != '"' || ve[-1] != '"') return false;
    const char* p = vs + 1;
    const char* end = ve - 1;
    size_t o = 0;
    while (p < end && o + 4 < out_cap) {
        if (*p == '\\' && p + 1 < end) {
            p++;
            switch (*p) {
                case '"':  out[o++] = '"';  p++; break;
                case '\\': out[o++] = '\\'; p++; break;
                case '/':  out[o++] = '/';  p++; break;
                case 'b':  out[o++] = '\b'; p++; break;
                case 'f':  out[o++] = '\f'; p++; break;
                case 'n':  out[o++] = '\n'; p++; break;
                case 'r':  out[o++] = '\r'; p++; break;
                case 't':  out[o++] = '\t'; p++; break;
                case 'u':
                    if (p + 5 <= end) {
                        char hex[5] = { p[1], p[2], p[3], p[4], 0 };
                        uint32_t cp = (uint32_t)strtoul(hex, NULL, 16);
                        p += 5;
                        /* Handle UTF-16 surrogate pairs */
                        if (cp >= 0xD800 && cp <= 0xDBFF && p + 6 <= end && p[0] == '\\' && p[1] == 'u') {
                            char hex2[5] = { p[2], p[3], p[4], p[5], 0 };
                            uint32_t lo = (uint32_t)strtoul(hex2, NULL, 16);
                            if (lo >= 0xDC00 && lo <= 0xDFFF) {
                                cp = 0x10000 + (((cp - 0xD800) << 10) | (lo - 0xDC00));
                                p += 6;
                            }
                        }
                        if (cp < 0x80) {
                            out[o++] = (char)cp;
                        } else if (cp < 0x800) {
                            out[o++] = (char)(0xC0 | (cp >> 6));
                            out[o++] = (char)(0x80 | (cp & 0x3F));
                        } else if (cp < 0x10000) {
                            out[o++] = (char)(0xE0 | (cp >> 12));
                            out[o++] = (char)(0x80 | ((cp >> 6) & 0x3F));
                            out[o++] = (char)(0x80 | (cp & 0x3F));
                        } else {
                            out[o++] = (char)(0xF0 | (cp >> 18));
                            out[o++] = (char)(0x80 | ((cp >> 12) & 0x3F));
                            out[o++] = (char)(0x80 | ((cp >> 6) & 0x3F));
                            out[o++] = (char)(0x80 | (cp & 0x3F));
                        }
                    } else {
                        p++;
                    }
                    break;
                default:
                    out[o++] = *p++;
                    break;
            }
        } else {
            out[o++] = *p++;
        }
    }
    out[o] = '\0';
    return true;
}

static bool json_get_string(const char* json, const char* key, char* out, size_t cap) {
    const char *vs, *ve;
    if (!json_find_key(json, key, &vs, &ve)) return false;
    return json_unescape_string(vs, ve, out, cap);
}

static bool json_get_int64(const char* json, const char* key, int64_t* out) {
    const char *vs, *ve;
    if (!json_find_key(json, key, &vs, &ve)) return false;
    if (*vs == '-' || (*vs >= '0' && *vs <= '9')) {
        *out = strtoll(vs, NULL, 10);
        return true;
    }
    return false;
}

static bool json_get_bool(const char* json, const char* key, bool* out) {
    const char *vs, *ve;
    if (!json_find_key(json, key, &vs, &ve)) return false;
    if ((size_t)(ve - vs) == 4 && memcmp(vs, "true", 4) == 0) { *out = true; return true; }
    if ((size_t)(ve - vs) == 5 && memcmp(vs, "false", 5) == 0) { *out = false; return true; }
    if (*vs == '1') { *out = true; return true; }
    if (*vs == '0') { *out = false; return true; }
    return false;
}

/* --------------------------------------------------------------------------
 * Foreground Anchor Window Thread (Required by ImeService voice admission)
 * -------------------------------------------------------------------------- */

#define WM_BRIDGE_ENSURE_FG (WM_APP + 1)

static LRESULT CALLBACK bridge_wnd_proc(HWND hwnd, UINT msg, WPARAM wParam, LPARAM lParam) {
    if (msg == WM_BRIDGE_ENSURE_FG) {
        ShowWindow(hwnd, SW_SHOW);
        SetForegroundWindow(hwnd);
        SetFocus(hwnd);
        return 1;
    }
    return DefWindowProcW(hwnd, msg, wParam, lParam);
}

static DWORD WINAPI gui_thread_proc(LPVOID param) {
    (void)param;
    WNDCLASSW wc;
    memset(&wc, 0, sizeof(wc));
    wc.lpfnWndProc = bridge_wnd_proc;
    wc.hInstance = GetModuleHandleW(NULL);
    wc.lpszClassName = L"DoubaoWineBridgeHostWnd";
    RegisterClassW(&wc);

    g_hwnd = CreateWindowExW(
        0, wc.lpszClassName, L"DoubaoWineBridgeHost",
        WS_OVERLAPPEDWINDOW, 10, 10, 100, 100,
        NULL, NULL, wc.hInstance, NULL);
    if (g_hwnd) {
        ShowWindow(g_hwnd, SW_SHOW);
        SetForegroundWindow(g_hwnd);
        SetFocus(g_hwnd);
    }
    SetEvent(g_hwnd_ready_evt);

    MSG msg;
    while (GetMessageW(&msg, NULL, 0, 0) > 0) {
        TranslateMessage(&msg);
        DispatchMessageW(&msg);
    }
    if (g_hwnd) {
        DestroyWindow(g_hwnd);
        g_hwnd = NULL;
    }
    return 0;
}

static void ensure_foreground_hwnd(void) {
    if (!g_hwnd) return;
    DWORD fg_pid = 0;
    HWND fg = GetForegroundWindow();
    if (fg) GetWindowThreadProcessId(fg, &fg_pid);
    if (fg != g_hwnd || fg_pid != GetCurrentProcessId()) {
        DWORD_PTR res = 0;
        SendMessageTimeoutW(g_hwnd, WM_BRIDGE_ENSURE_FG, 0, 0,
                            SMTO_ABORTIFHUNG | SMTO_NORMAL, 200, &res);
    }
}

/* --------------------------------------------------------------------------
 * RpcClient Vtable Helpers (Verified POD slots)
 * -------------------------------------------------------------------------- */

static bool rpc_vtable_send_heart(void) {
    if (!g_rpcClient) return false;
    void** vtbl = *(void***)g_rpcClient;
    return ((vfn_SendHeart)vtbl[0x08 / 8])(g_rpcClient) != 0;
}

static bool rpc_vtable_activate(void) {
    if (!g_rpcClient) return false;
    void** vtbl = *(void***)g_rpcClient;
    return ((vfn_Activate)vtbl[0x10 / 8])(g_rpcClient) != 0;
}

static bool rpc_vtable_reload_config(int32_t flag) {
    if (!g_rpcClient) return false;
    void** vtbl = *(void***)g_rpcClient;
    return ((vfn_ReloadConfig)vtbl[0xC8 / 8])(g_rpcClient, flag) != 0;
}

static bool rpc_vtable_set_input_state(int32_t input_type, bool state) {
    if (!g_rpcClient) return false;
    void** vtbl = *(void***)g_rpcClient;
    return ((vfn_SetInputState)vtbl[0xE0 / 8])(g_rpcClient, input_type, state ? 1 : 0) != 0;
}

/* --------------------------------------------------------------------------
 * X11 Keysym + Fcitx5 KeyState -> Doubao Packed Keycode
 * -------------------------------------------------------------------------- */

static bool is_modifier_vk(uint8_t vk) {
    return vk == VK_LSHIFT || vk == VK_RSHIFT || vk == VK_SHIFT ||
           vk == VK_LCONTROL || vk == VK_RCONTROL || vk == VK_CONTROL ||
           vk == VK_LMENU || vk == VK_RMENU || vk == VK_MENU;
}

static bool keysym_to_oime_keycode(uint32_t keysym, uint32_t fcitx_state,
                                   bool is_release, int32_t* out_packed, uint8_t* out_vk) {
    uint8_t vk = 0;
    bool implied_shift = false;

    if (keysym >= 'a' && keysym <= 'z') {
        vk = (uint8_t)('A' + (keysym - 'a'));
    } else if (keysym >= 'A' && keysym <= 'Z') {
        vk = (uint8_t)keysym;
    } else if (keysym >= '0' && keysym <= '9') {
        vk = (uint8_t)keysym;
    } else {
        switch (keysym) {
            case 0x0020: vk = VK_SPACE; break;
            /* Shifted top-row digits */
            case '!': vk = '1'; implied_shift = true; break;
            case '@': vk = '2'; implied_shift = true; break;
            case '#': vk = '3'; implied_shift = true; break;
            case '$': vk = '4'; implied_shift = true; break;
            case '%': vk = '5'; implied_shift = true; break;
            case '^': vk = '6'; implied_shift = true; break;
            case '&': vk = '7'; implied_shift = true; break;
            case '*': vk = '8'; implied_shift = true; break;
            case '(': vk = '9'; implied_shift = true; break;
            case ')': vk = '0'; implied_shift = true; break;
            /* OEM punctuation (unshifted & shifted) */
            case '-': vk = VK_OEM_MINUS; break;
            case '_': vk = VK_OEM_MINUS; implied_shift = true; break;
            case '=': vk = VK_OEM_PLUS; break;
            case '+': vk = VK_OEM_PLUS; implied_shift = true; break;
            case '[': vk = VK_OEM_4; break;
            case '{': vk = VK_OEM_4; implied_shift = true; break;
            case ']': vk = VK_OEM_6; break;
            case '}': vk = VK_OEM_6; implied_shift = true; break;
            case '\\': vk = VK_OEM_5; break;
            case '|': vk = VK_OEM_5; implied_shift = true; break;
            case ';': vk = VK_OEM_1; break;
            case ':': vk = VK_OEM_1; implied_shift = true; break;
            case '\'': vk = VK_OEM_7; break;
            case '"': vk = VK_OEM_7; implied_shift = true; break;
            case ',': vk = VK_OEM_COMMA; break;
            case '<': vk = VK_OEM_COMMA; implied_shift = true; break;
            case '.': vk = VK_OEM_PERIOD; break;
            case '>': vk = VK_OEM_PERIOD; implied_shift = true; break;
            case '/': vk = VK_OEM_2; break;
            case '?': vk = VK_OEM_2; implied_shift = true; break;
            case '`': vk = VK_OEM_3; break;
            case '~': vk = VK_OEM_3; implied_shift = true; break;
            /* Navigation & editing */
            case 0xFF08: vk = VK_BACK; break;
            case 0xFF09: vk = VK_TAB; break;
            case 0xFF0D: case 0xFF8D: vk = VK_RETURN; break;
            case 0xFF1B: vk = VK_ESCAPE; break;
            case 0xFFFF: case 0xFF9F: vk = VK_DELETE; break;
            case 0xFF50: case 0xFF95: vk = VK_HOME; break;
            case 0xFF51: case 0xFF96: vk = VK_LEFT; break;
            case 0xFF52: case 0xFF97: vk = VK_UP; break;
            case 0xFF53: case 0xFF98: vk = VK_RIGHT; break;
            case 0xFF54: case 0xFF99: vk = VK_DOWN; break;
            case 0xFF55: case 0xFF9A: vk = VK_PRIOR; break;
            case 0xFF56: case 0xFF9B: vk = VK_NEXT; break;
            case 0xFF57: case 0xFF9C: vk = VK_END; break;
            /* Numpad */
            case 0xFFB0: vk = VK_NUMPAD0; break;
            case 0xFFB1: vk = VK_NUMPAD1; break;
            case 0xFFB2: vk = VK_NUMPAD2; break;
            case 0xFFB3: vk = VK_NUMPAD3; break;
            case 0xFFB4: vk = VK_NUMPAD4; break;
            case 0xFFB5: vk = VK_NUMPAD5; break;
            case 0xFFB6: vk = VK_NUMPAD6; break;
            case 0xFFB7: vk = VK_NUMPAD7; break;
            case 0xFFB8: vk = VK_NUMPAD8; break;
            case 0xFFB9: vk = VK_NUMPAD9; break;
            case 0xFFAA: vk = VK_MULTIPLY; break;
            case 0xFFAB: vk = VK_ADD; break;
            case 0xFFAD: vk = VK_SUBTRACT; break;
            case 0xFFAE: vk = VK_DECIMAL; break;
            case 0xFFAF: vk = VK_DIVIDE; break;
            /* Modifiers (side-normalized per ABI_SPECS.md) */
            case 0xFFE1: vk = VK_LSHIFT; break;
            case 0xFFE2: vk = VK_RSHIFT; break;
            case 0xFFE3: vk = VK_LCONTROL; break;
            case 0xFFE4: vk = VK_RCONTROL; break;
            case 0xFFE9: vk = VK_LMENU; break;
            case 0xFFEA: vk = VK_RMENU; break;
            case 0xFFE5: vk = VK_CAPITAL; break;
            default:
                return false;
        }
    }

    bool ctrl  = (fcitx_state & FCITX_STATE_CTRL)  != 0;
    bool alt   = (fcitx_state & FCITX_STATE_ALT)   != 0;
    bool shift = ((fcitx_state & FCITX_STATE_SHIFT) != 0) || implied_shift;
    bool caps  = (fcitx_state & FCITX_STATE_CAPS)  != 0;

    if (vk == VK_CAPITAL && !is_release) {
        caps = !caps;
    }

    uint32_t packed = (uint32_t)vk
        | (ctrl  ? OIME_MOD_CTRL  : 0u)
        | (alt   ? OIME_MOD_ALT   : 0u)
        | (shift ? OIME_MOD_SHIFT : 0u)
        | (caps  ? OIME_MOD_CAPS  : 0u);

    *out_packed = (int32_t)packed;
    if (out_vk) *out_vk = vk;
    return true;
}

/* --------------------------------------------------------------------------
 * Candidate List Parsing & Paginated Typing Snapshot
 * -------------------------------------------------------------------------- */

typedef struct {
    char   preedit[1024];
    int32_t preedit_cursor;
    char   raw_cands[16384];
    const char* cand_ptrs[MAX_CANDS];
    int    cand_count;
    int32_t selection;
    int32_t raw_has_prev;
    int32_t raw_has_next;
    int32_t is_chinese;
} EngineSnapshot;

/* Must be called with g_rpc_lock held */
static void fetch_engine_snapshot(EngineSnapshot* snap) {
    memset(snap, 0, sizeof(*snap));
    snap->preedit_cursor = 0;
    snap->selection = 0;
    snap->is_chinese = 1;

    int32_t cur = 0;
    int32_t clen = pGetCompTextUtf8(OIME_PIPE_ADDR, snap->preedit, (int32_t)sizeof(snap->preedit) - 1, &cur);
    if (clen < 0) {
        snap->preedit[0] = '\0';
        snap->preedit_cursor = 0;
    } else {
        snap->preedit[clen] = '\0';
        snap->preedit_cursor = cur;
    }

    int32_t sel = 0, hp = 0, hn = 0;
    int32_t cand_len = pGetCandidateListUtf8(OIME_PIPE_ADDR, snap->raw_cands,
                                             (int32_t)sizeof(snap->raw_cands) - 1,
                                             &sel, &hp, &hn);
    if (cand_len > 0) {
        snap->raw_cands[cand_len] = '\0';
        char* p = snap->raw_cands;
        while (*p && snap->cand_count < MAX_CANDS) {
            char* nl = strchr(p, '\n');
            if (nl) *nl = '\0';
            if (*p != '\0') {
                snap->cand_ptrs[snap->cand_count++] = p;
            }
            if (!nl) break;
            p = nl + 1;
        }
        snap->selection = (sel >= 0 && sel < snap->cand_count) ? sel : 0;
        snap->raw_has_prev = hp;
        snap->raw_has_next = hn;
    }

    int32_t cn = 1;
    if (pGetInputState(OIME_PIPE_ADDR, 1, &cn)) {
        snap->is_chinese = cn;
    }
}

/* Move ImeService internal selection index in UI-less mode (each OEM_PLUS/MINUS = +/-1) */
static void step_ime_selection_locked(int target_sel, const char* app) {
    EngineSnapshot cur;
    fetch_engine_snapshot(&cur);
    if (cur.cand_count <= 0) return;
    if (target_sel < 0) target_sel = 0;
    if (target_sel >= cur.cand_count) target_sel = cur.cand_count - 1;

    int delta = target_sel - cur.selection;
    int vk = (delta > 0) ? VK_OEM_PLUS : VK_OEM_MINUS;
    int steps = (delta > 0) ? delta : -delta;
    if (steps > MAX_CANDS) steps = MAX_CANDS;
    for (int i = 0; i < steps; i++) {
        pKeyDown(OIME_PIPE_ADDR, vk, GetTickCount64(), app);
        pKeyUp(OIME_PIPE_ADDR, vk);
    }
}

static void append_typing_result_json(StrBuf* sb, uint64_t req_id, bool handled,
                                      const char* commit, const EngineSnapshot* snap) {
    int ps = g_page_size > 0 ? g_page_size : DEFAULT_PAGE_SIZE;
    int total_cands = snap->cand_count;
    int total_pages = (total_cands > 0) ? ((total_cands + ps - 1) / ps) : 0;

    if (total_cands == 0) {
        g_page = 0;
    } else {
        /* Keep page aligned with engine selection */
        g_page = snap->selection / ps;
        if (g_page >= total_pages) g_page = total_pages - 1;
        if (g_page < 0) g_page = 0;
    }

    int page_start = g_page * ps;
    int page_end = page_start + ps;
    if (page_end > total_cands) page_end = total_cands;
    int cursor_in_page = (total_cands > 0) ? (snap->selection - page_start) : 0;
    if (cursor_in_page < 0) cursor_in_page = 0;
    if (page_end > page_start && cursor_in_page >= (page_end - page_start)) {
        cursor_in_page = (page_end - page_start) - 1;
    }

    bool has_prev = (g_page > 0);
    bool has_next = (page_end < total_cands);

    sb_append(sb, "{\"id\":");
    sb_append_uint64(sb, req_id);
    sb_append(sb, ",\"ok\":true,\"handled\":");
    sb_append(sb, handled ? "true" : "false");
    sb_append(sb, ",\"commit\":");
    sb_append_json_str(sb, commit ? commit : "");
    sb_append(sb, ",\"preedit\":");
    sb_append_json_str(sb, snap->preedit);
    sb_append(sb, ",\"preedit_cursor\":");
    sb_append_int64(sb, snap->preedit_cursor);
    sb_append(sb, ",\"candidates\":[");
    for (int i = page_start; i < page_end; i++) {
        if (i > page_start) sb_append_char(sb, ',');
        sb_append_json_str(sb, snap->cand_ptrs[i]);
    }
    sb_append(sb, "],\"selection\":");
    sb_append_int64(sb, cursor_in_page);
    sb_append(sb, ",\"global_selection\":");
    sb_append_int64(sb, snap->selection);
    sb_append(sb, ",\"total_candidates\":");
    sb_append_int64(sb, total_cands);
    sb_append(sb, ",\"page\":");
    sb_append_int64(sb, g_page);
    sb_append(sb, ",\"total_pages\":");
    sb_append_int64(sb, total_pages > 0 ? total_pages : 1);
    sb_append(sb, ",\"page_size\":");
    sb_append_int64(sb, ps);
    sb_append(sb, ",\"has_prev\":");
    sb_append(sb, has_prev ? "true" : "false");
    sb_append(sb, ",\"has_next\":");
    sb_append(sb, has_next ? "true" : "false");
    sb_append(sb, ",\"is_chinese\":");
    sb_append(sb, snap->is_chinese ? "true" : "false");
    sb_append_char(sb, '}');
}

/* --------------------------------------------------------------------------
 * Voice Polling Background Thread
 * -------------------------------------------------------------------------- */

static DWORD WINAPI voice_poller_thread(LPVOID param) {
    (void)param;
    char comp[4096];
    char vbuf[4096];

    while (InterlockedCompareExchange(&g_running, 1, 1)) {
        bool active = false;
        EnterCriticalSection(&g_rpc_lock);
        active = g_voice_active;
        LeaveCriticalSection(&g_rpc_lock);

        if (!active) {
            WaitForSingleObject(g_voice_wake_evt, 250);
            continue;
        }

        Sleep(50);

        char emit_partial[4096] = {0};
        char emit_commit[4096] = {0};
        char sess_copy[128] = {0};
        uint64_t ime_sess = 0;
        uint64_t duration_ms = 0;
        bool do_partial = false;
        bool do_commit = false;
        bool do_done = false;

        EnterCriticalSection(&g_rpc_lock);
        if (g_voice_active) {
            uint64_t now = GetTickCount64();
            duration_ms = (now >= g_voice_start_ms) ? (now - g_voice_start_ms) : 0;
            strncpy(sess_copy, g_voice_session_id, sizeof(sess_copy) - 1);

            int32_t vstate = pSimpleMessage(OIME_PIPE_ADDR, MSG_VOICE_STATE, 0, 0);

            int32_t cur = 0;
            comp[0] = '\0';
            int32_t clen = pGetCompTextUtf8(OIME_PIPE_ADDR, comp, (int32_t)sizeof(comp) - 1, &cur);
            if (clen > 0) {
                comp[clen] = '\0';
                if (strcmp(comp, g_voice_last_partial) != 0) {
                    strncpy(g_voice_last_partial, comp, sizeof(g_voice_last_partial) - 1);
                    strncpy(emit_partial, comp, sizeof(emit_partial) - 1);
                    do_partial = true;
                }
            }

            vbuf[0] = '\0';
            uint64_t vs = 0;
            int32_t vlen = pPeekVoiceCommitUtf8(OIME_PIPE_ADDR, &vs, vbuf, (int32_t)sizeof(vbuf) - 1);
            if (vlen > 0) {
                vbuf[vlen] = '\0';
                pAckVoiceCommit(OIME_PIPE_ADDR, vs, 1);
                strncpy(emit_commit, vbuf, sizeof(emit_commit) - 1);
                ime_sess = vs;
                do_commit = true;
                g_voice_committed = true;
            }

            if (g_voice_stopping) {
                uint64_t since_stop = (now >= g_voice_stop_ms) ? (now - g_voice_stop_ms) : 0;
                if (g_voice_committed || (vstate == 0 && since_stop >= 400) || since_stop >= 8000) {
                    g_voice_active = false;
                    g_voice_stopping = false;
                    g_voice_last_partial[0] = '\0';
                    do_done = true;
                }
            }
        }
        LeaveCriticalSection(&g_rpc_lock);

        if (do_partial) {
            StrBuf sb;
            sb_init(&sb, 512);
            sb_append(&sb, "{\"event\":\"voice_partial\",\"session_id\":");
            sb_append_json_str(&sb, sess_copy);
            sb_append(&sb, ",\"text\":");
            sb_append_json_str(&sb, emit_partial);
            sb_append(&sb, ",\"duration_ms\":");
            sb_append_uint64(&sb, duration_ms);
            sb_append_char(&sb, '}');
            emit_line(sb.data, sb.len);
            sb_free(&sb);
        }
        if (do_commit) {
            StrBuf sb;
            sb_init(&sb, 512);
            sb_append(&sb, "{\"event\":\"voice_commit\",\"session_id\":");
            sb_append_json_str(&sb, sess_copy);
            sb_append(&sb, ",\"text\":");
            sb_append_json_str(&sb, emit_commit);
            sb_append(&sb, ",\"session\":");
            sb_append_uint64(&sb, ime_sess);
            sb_append_char(&sb, '}');
            emit_line(sb.data, sb.len);
            sb_free(&sb);
        }
        if (do_done) {
            StrBuf sb;
            sb_init(&sb, 256);
            sb_append(&sb, "{\"event\":\"voice_done\",\"session_id\":");
            sb_append_json_str(&sb, sess_copy);
            sb_append_char(&sb, '}');
            emit_line(sb.data, sb.len);
            sb_free(&sb);
        }
    }
    return 0;
}

/* --------------------------------------------------------------------------
 * Settings Pipe Client (\\.\pipe\DoubaoIme\settings-rpc, 4-byte LE framing)
 * -------------------------------------------------------------------------- */

static int call_settings_pipe(const char* req_json, char** out_resp, uint32_t* out_len, DWORD* out_err) {
    *out_resp = NULL;
    *out_len = 0;
    *out_err = 0;

    HANDLE h = INVALID_HANDLE_VALUE;
    for (int attempt = 0; attempt < 25; attempt++) {
        h = CreateFileA(SETTINGS_PIPE_ADDR, GENERIC_READ | GENERIC_WRITE,
                        0, NULL, OPEN_EXISTING, 0, NULL);
        if (h != INVALID_HANDLE_VALUE) break;
        DWORD err = GetLastError();
        if (err == ERROR_PIPE_BUSY || err == ERROR_FILE_NOT_FOUND) {
            WaitNamedPipeA(SETTINGS_PIPE_ADDR, 300);
            Sleep(30);
            continue;
        }
        *out_err = err;
        return -1;
    }
    if (h == INVALID_HANDLE_VALUE) {
        *out_err = GetLastError();
        return -1;
    }

    uint32_t len = (uint32_t)strlen(req_json);
    DWORD wr = 0;
    if (!WriteFile(h, &len, 4, &wr, NULL) || wr != 4 ||
        !WriteFile(h, req_json, len, &wr, NULL) || wr != len) {
        *out_err = GetLastError();
        CloseHandle(h);
        return -2;
    }
    FlushFileBuffers(h);

    uint32_t rlen = 0;
    DWORD rd = 0;
    if (!ReadFile(h, &rlen, 4, &rd, NULL) || rd != 4) {
        *out_err = GetLastError();
        CloseHandle(h);
        return -3;
    }
    if (rlen > (4u * 1024u * 1024u)) {
        CloseHandle(h);
        return -4;
    }
    char* buf = (char*)malloc((size_t)rlen + 1);
    if (!buf) {
        CloseHandle(h);
        return -5;
    }
    uint32_t got = 0;
    while (got < rlen) {
        DWORD chunk = 0;
        if (!ReadFile(h, buf + got, rlen - got, &chunk, NULL) || chunk == 0) {
            *out_err = GetLastError();
            free(buf);
            CloseHandle(h);
            return -6;
        }
        got += chunk;
    }
    buf[got] = '\0';
    CloseHandle(h);
    *out_resp = buf;
    *out_len = got;
    return 0;
}

/* --------------------------------------------------------------------------
 * DLL Loading & Startup Initialization
 * -------------------------------------------------------------------------- */

static void get_version_dir(wchar_t* out, size_t cap) {
    DWORD cb = (DWORD)(cap * sizeof(wchar_t));
    DWORD type = 0;
    if (RegGetValueW(HKEY_LOCAL_MACHINE, L"SOFTWARE\\DoubaoIme", L"VersionDir",
                     RRF_RT_REG_SZ, &type, out, &cb) == ERROR_SUCCESS && out[0]) {
        return;
    }
    wcsncpy(out, L"C:\\Program Files\\DoubaoIME\\versions\\v1.2.2.15", cap - 1);
    out[cap - 1] = L'\0';
}

static bool init_doubao_dlls(const wchar_t* ver_dir) {
    SetDllDirectoryW(ver_dir);
    wchar_t path[MAX_PATH * 2];

    _snwprintf(path, MAX_PATH * 2, L"%ls\\doubaoime-rpc-new.dll", ver_dir);
    g_hRpc = LoadLibraryW(path);
    if (!g_hRpc) {
        return false;
    }

    pCreateRpcClient       = (fn_CreateRpcClient)GetProcAddress(g_hRpc, "CreateRpcClient");
    pDestroyRpcClient      = (fn_DestroyRpcClient)GetProcAddress(g_hRpc, "DestroyRpcClient");
    pEnsureServerRunning   = (fn_EnsureServerRunning)GetProcAddress(g_hRpc, "RpcPipe_EnsureServerRunning");
    pFocusIn               = (fn_FocusIn)GetProcAddress(g_hRpc, "RpcPipe_FocusIn");
    pFocusInEx             = (fn_FocusInEx)GetProcAddress(g_hRpc, "RpcPipe_FocusInEx");
    pFocusOut              = (fn_FocusOut)GetProcAddress(g_hRpc, "RpcPipe_FocusOut");
    pDeActivate            = (fn_DeActivate)GetProcAddress(g_hRpc, "RpcPipe_DeActivate");
    pKeyDown               = (fn_KeyDown)GetProcAddress(g_hRpc, "RpcPipe_KeyDown");
    pKeyUp                 = (fn_KeyUp)GetProcAddress(g_hRpc, "RpcPipe_KeyUp");
    pSetUIElementShowState = (fn_SetUIElementShowState)GetProcAddress(g_hRpc, "RpcPipe_SetUIElementShowState");
    pGetInputState         = (fn_GetInputState)GetProcAddress(g_hRpc, "RpcPipe_GetInputState");
    pGetCommitTextUtf8     = (fn_GetCommitTextUtf8)GetProcAddress(g_hRpc, "RpcPipe_GetCommitTextUtf8");
    pGetCompTextUtf8       = (fn_GetCompTextUtf8)GetProcAddress(g_hRpc, "RpcPipe_GetCompTextUtf8");
    pGetCandidateListUtf8  = (fn_GetCandidateListUtf8)GetProcAddress(g_hRpc, "RpcPipe_GetCandidateListUtf8");
    pSimpleMessage         = (fn_SimpleMessage)GetProcAddress(g_hRpc, "RpcPipe_SimpleMessage");
    pSimpleMessageEx       = (fn_SimpleMessageEx)GetProcAddress(g_hRpc, "RpcPipe_SimpleMessageEx");
    pPeekVoiceCommitUtf8   = (fn_PeekVoiceCommitUtf8)GetProcAddress(g_hRpc, "RpcPipe_PeekVoiceCommitUtf8");
    pAckVoiceCommit        = (fn_AckVoiceCommit)GetProcAddress(g_hRpc, "RpcPipe_AckVoiceCommit");

    if (!pCreateRpcClient || !pKeyDown || !pKeyUp || !pGetCompTextUtf8 ||
        !pGetCandidateListUtf8 || !pGetCommitTextUtf8 || !pSetUIElementShowState) {
        return false;
    }

    /* Optional NativeRuntime DLL for account_store / account_meta */
    _snwprintf(path, MAX_PATH * 2, L"%ls\\DoubaoIme.Settings.NativeRuntime.dll", ver_dir);
    g_hNative = LoadLibraryW(path);
    if (g_hNative) {
        pStoreOpen        = (fn_store_open)GetProcAddress(g_hNative, "account_store_open");
        pStoreExecute     = (fn_store_execute)GetProcAddress(g_hNative, "account_store_execute");
        pStoreClose       = (fn_store_close)GetProcAddress(g_hNative, "account_store_close");
        pInitApplog       = (fn_init_applog)GetProcAddress(g_hNative, "settings_runtime_init_applog");
        pTryGetDeviceId   = (fn_get_device_id)GetProcAddress(g_hNative, "settings_runtime_try_get_device_id");
        pGetDeviceId      = (fn_get_device_id)GetProcAddress(g_hNative, "settings_runtime_get_device_id");
        pGetAccountConfig = (fn_get_account_config)GetProcAddress(g_hNative, "settings_runtime_get_account_config");
        pBdmsStatus       = (fn_bdms_status)GetProcAddress(g_hNative, "settings_runtime_bdms_status");
    }

    return true;
}

static bool connect_to_ime_service(int timeout_ms) {
    uint64_t deadline = GetTickCount64() + (uint64_t)timeout_ms;
    while (GetTickCount64() < deadline) {
        if (WaitNamedPipeA(OIME_PIPE_ADDR, 250)) {
            g_rpcClient = pCreateRpcClient(OIME_PIPE_ADDR);
            if (g_rpcClient) {
                rpc_vtable_activate();
                pSetUIElementShowState(OIME_PIPE_ADDR, 0);
                ensure_foreground_hwnd();
                if (pFocusInEx) {
                    pFocusInEx(OIME_PIPE_ADDR, g_current_app, (uint64_t)(uintptr_t)g_hwnd);
                } else if (pFocusIn) {
                    pFocusIn(OIME_PIPE_ADDR, g_current_app);
                }
                return true;
            }
        }
        Sleep(100);
    }
    return false;
}

/* --------------------------------------------------------------------------
 * Command Dispatch
 * -------------------------------------------------------------------------- */

static void send_error(uint64_t req_id, const char* code, const char* msg) {
    StrBuf sb;
    sb_init(&sb, 256);
    sb_append(&sb, "{\"id\":");
    sb_append_uint64(&sb, req_id);
    sb_append(&sb, ",\"ok\":false,\"error\":");
    sb_append_json_str(&sb, code);
    sb_append(&sb, ",\"message\":");
    sb_append_json_str(&sb, msg);
    sb_append_char(&sb, '}');
    emit_line(sb.data, sb.len);
    sb_free(&sb);
}

static void handle_command(const char* line) {
    char op[64] = {0};
    int64_t id_signed = 0;
    json_get_int64(line, "id", &id_signed);
    uint64_t req_id = (id_signed > 0) ? (uint64_t)id_signed : 0;

    if (!json_get_string(line, "op", op, sizeof(op))) {
        send_error(req_id, "missing_op", "request missing op field");
        return;
    }

    int64_t ps_override = 0;
    if (json_get_int64(line, "page_size", &ps_override) && ps_override >= 1 && ps_override <= 9) {
        g_page_size = (int)ps_override;
    }

    /* 1. ping */
    if (strcmp(op, "ping") == 0) {
        bool alive = false;
        EnterCriticalSection(&g_rpc_lock);
        alive = rpc_vtable_send_heart();
        LeaveCriticalSection(&g_rpc_lock);

        StrBuf sb;
        sb_init(&sb, 128);
        sb_append(&sb, "{\"id\":");
        sb_append_uint64(&sb, req_id);
        sb_append(&sb, ",\"ok\":true,\"alive\":true,\"server_alive\":");
        sb_append(&sb, alive ? "true" : "false");
        sb_append_char(&sb, '}');
        emit_line(sb.data, sb.len);
        sb_free(&sb);
        return;
    }

    /* 2. quit */
    if (strcmp(op, "quit") == 0) {
        StrBuf sb;
        sb_init(&sb, 64);
        sb_append(&sb, "{\"id\":");
        sb_append_uint64(&sb, req_id);
        sb_append(&sb, ",\"ok\":true}");
        emit_line(sb.data, sb.len);
        sb_free(&sb);
        InterlockedExchange(&g_running, 0);
        return;
    }

    /* 3. focus_in */
    if (strcmp(op, "focus_in") == 0) {
        char app[256] = {0};
        if (json_get_string(line, "app", app, sizeof(app)) && app[0]) {
            strncpy(g_current_app, app, sizeof(g_current_app) - 1);
        }
        bool has_cn = false, cn_val = true;
        has_cn = json_get_bool(line, "cn_mode", &cn_val);

        ensure_foreground_hwnd();
        int32_t is_cn = 1;
        EnterCriticalSection(&g_rpc_lock);
        pSetUIElementShowState(OIME_PIPE_ADDR, 0);
        if (pFocusInEx) {
            pFocusInEx(OIME_PIPE_ADDR, g_current_app, (uint64_t)(uintptr_t)g_hwnd);
        } else if (pFocusIn) {
            pFocusIn(OIME_PIPE_ADDR, g_current_app);
        }
        if (has_cn) {
            rpc_vtable_set_input_state(1, cn_val);
            pSimpleMessage(OIME_PIPE_ADDR, MSG_SYNC_CN_EN, cn_val ? 1 : 0, 0);
        }
        pGetInputState(OIME_PIPE_ADDR, 1, &is_cn);
        LeaveCriticalSection(&g_rpc_lock);

        StrBuf sb;
        sb_init(&sb, 128);
        sb_append(&sb, "{\"id\":");
        sb_append_uint64(&sb, req_id);
        sb_append(&sb, ",\"ok\":true,\"is_chinese\":");
        sb_append(&sb, is_cn ? "true" : "false");
        sb_append_char(&sb, '}');
        emit_line(sb.data, sb.len);
        sb_free(&sb);
        return;
    }

    /* 4. focus_out */
    if (strcmp(op, "focus_out") == 0) {
        EnterCriticalSection(&g_rpc_lock);
        if (pFocusOut) pFocusOut(OIME_PIPE_ADDR);
        g_page = 0;
        g_last_preedit[0] = '\0';
        LeaveCriticalSection(&g_rpc_lock);

        StrBuf sb;
        sb_init(&sb, 64);
        sb_append(&sb, "{\"id\":");
        sb_append_uint64(&sb, req_id);
        sb_append(&sb, ",\"ok\":true}");
        emit_line(sb.data, sb.len);
        sb_free(&sb);
        return;
    }

    /* 5. set_mode_cn_en / set_input_state */
    if (strcmp(op, "set_mode_cn_en") == 0 || strcmp(op, "set_input_state") == 0) {
        int64_t input_type = 1;
        bool state = true;
        if (strcmp(op, "set_mode_cn_en") == 0) {
            json_get_bool(line, "cn_mode", &state);
        } else {
            json_get_int64(line, "input_type", &input_type);
            json_get_bool(line, "state", &state);
        }
        int32_t readback = state ? 1 : 0;
        EnterCriticalSection(&g_rpc_lock);
        rpc_vtable_set_input_state((int32_t)input_type, state);
        if (input_type == 1) {
            pSimpleMessage(OIME_PIPE_ADDR, MSG_SYNC_CN_EN, state ? 1 : 0, 0);
        }
        pGetInputState(OIME_PIPE_ADDR, (int32_t)input_type, &readback);
        LeaveCriticalSection(&g_rpc_lock);

        StrBuf sb;
        sb_init(&sb, 128);
        sb_append(&sb, "{\"id\":");
        sb_append_uint64(&sb, req_id);
        sb_append(&sb, ",\"ok\":true,\"input_type\":");
        sb_append_int64(&sb, input_type);
        sb_append(&sb, ",\"state\":");
        sb_append(&sb, readback ? "true" : "false");
        sb_append(&sb, ",\"is_chinese\":");
        sb_append(&sb, (input_type == 1 ? readback : 1) ? "true" : "false");
        sb_append_char(&sb, '}');
        emit_line(sb.data, sb.len);
        sb_free(&sb);
        return;
    }

    /* 6. get_input_state */
    if (strcmp(op, "get_input_state") == 0) {
        int32_t s1 = 1, s2 = 0, s3 = 0, s4 = 1;
        EnterCriticalSection(&g_rpc_lock);
        pGetInputState(OIME_PIPE_ADDR, 1, &s1);
        pGetInputState(OIME_PIPE_ADDR, 2, &s2);
        pGetInputState(OIME_PIPE_ADDR, 3, &s3);
        pGetInputState(OIME_PIPE_ADDR, 4, &s4);
        LeaveCriticalSection(&g_rpc_lock);

        StrBuf sb;
        sb_init(&sb, 192);
        sb_append(&sb, "{\"id\":");
        sb_append_uint64(&sb, req_id);
        sb_append(&sb, ",\"ok\":true,\"is_chinese\":");
        sb_append(&sb, s1 ? "true" : "false");
        sb_append(&sb, ",\"is_fullshape\":");
        sb_append(&sb, s2 ? "true" : "false");
        sb_append(&sb, ",\"is_traditional\":");
        sb_append(&sb, s3 ? "true" : "false");
        sb_append(&sb, ",\"is_ch_punct\":");
        sb_append(&sb, s4 ? "true" : "false");
        sb_append_char(&sb, '}');
        emit_line(sb.data, sb.len);
        sb_free(&sb);
        return;
    }

    /* 7. reload_config */
    if (strcmp(op, "reload_config") == 0) {
        int64_t flag = 0;
        json_get_int64(line, "flag", &flag);
        bool ok = false;
        EnterCriticalSection(&g_rpc_lock);
        ok = rpc_vtable_reload_config((int32_t)flag);
        LeaveCriticalSection(&g_rpc_lock);

        StrBuf sb;
        sb_init(&sb, 96);
        sb_append(&sb, "{\"id\":");
        sb_append_uint64(&sb, req_id);
        sb_append(&sb, ",\"ok\":");
        sb_append(&sb, ok ? "true" : "false");
        sb_append_char(&sb, '}');
        emit_line(sb.data, sb.len);
        sb_free(&sb);
        return;
    }

    /* 8. key_event */
    if (strcmp(op, "key_event") == 0) {
        int64_t keysym64 = 0, state64 = 0;
        bool is_release = false;
        char app[256] = {0};
        if (!json_get_int64(line, "keysym", &keysym64)) {
            send_error(req_id, "missing_keysym", "key_event requires keysym");
            return;
        }
        json_get_int64(line, "state", &state64);
        json_get_bool(line, "is_release", &is_release);
        if (!json_get_string(line, "app", app, sizeof(app)) || !app[0]) {
            strncpy(app, g_current_app, sizeof(app) - 1);
        }

        int32_t packed = 0;
        uint8_t vk = 0;
        if (!keysym_to_oime_keycode((uint32_t)keysym64, (uint32_t)state64, is_release, &packed, &vk)) {
            EngineSnapshot snap;
            EnterCriticalSection(&g_rpc_lock);
            fetch_engine_snapshot(&snap);
            LeaveCriticalSection(&g_rpc_lock);

            StrBuf sb;
            sb_init(&sb, 512);
            append_typing_result_json(&sb, req_id, false, "", &snap);
            emit_line(sb.data, sb.len);
            sb_free(&sb);
            return;
        }

        char commit[4096] = {0};
        EngineSnapshot snap;
        bool handled = false;

        EnterCriticalSection(&g_rpc_lock);
        if (is_release) {
            int32_t ku = pKeyUp(OIME_PIPE_ADDR, packed);
            /* Modifiers (e.g. Shift tap CN/EN switch) may update state on release */
            handled = is_modifier_vk(vk) && (ku > 0);
            fetch_engine_snapshot(&snap);
        } else {
            /* Check if we are currently composing for page-aware shortcuts */
            bool has_mods = ((uint32_t)state64 & (FCITX_STATE_CTRL | FCITX_STATE_ALT)) != 0;
            bool composing = (g_last_preedit[0] != '\0');
            bool in_vmode = (g_last_preedit[0] == 'v' || g_last_preedit[0] == 'V');
            int ps = g_page_size > 0 ? g_page_size : DEFAULT_PAGE_SIZE;

            if (composing && !in_vmode && !has_mods && (vk == VK_OEM_PLUS || vk == VK_NEXT)) {
                /* Page next while composing */
                EngineSnapshot before;
                fetch_engine_snapshot(&before);
                if (before.cand_count > 0) {
                    int next_page_start = ((before.selection / ps) + 1) * ps;
                    if (next_page_start < before.cand_count) {
                        step_ime_selection_locked(next_page_start, app);
                    }
                    handled = true;
                }
                fetch_engine_snapshot(&snap);
            } else if (composing && !in_vmode && !has_mods && (vk == VK_OEM_MINUS || vk == VK_PRIOR)) {
                /* Page prev while composing */
                EngineSnapshot before;
                fetch_engine_snapshot(&before);
                if (before.cand_count > 0) {
                    int cur_page = before.selection / ps;
                    if (cur_page > 0) {
                        step_ime_selection_locked((cur_page - 1) * ps, app);
                    }
                    handled = true;
                }
                fetch_engine_snapshot(&snap);
            } else if (composing && !in_vmode && !has_mods && vk >= '1' && vk <= '9' && (vk - '1') < ps) {
                /* Page-aware digit candidate selection */
                EngineSnapshot before;
                fetch_engine_snapshot(&before);
                int idx_in_page = (int)(vk - '1');
                int cur_page = before.selection / ps;
                int target = cur_page * ps + idx_in_page;
                if (before.cand_count > 0 && target < before.cand_count) {
                    step_ime_selection_locked(target, app);
                    int32_t kd = pKeyDown(OIME_PIPE_ADDR, VK_SPACE, GetTickCount64(), app);
                    handled = (kd > 0);
                    if (kd > 0) {
                        int32_t clen = pGetCommitTextUtf8(OIME_PIPE_ADDR, commit, (int32_t)sizeof(commit) - 1);
                        if (clen > 0) commit[clen] = '\0';
                    }
                    pKeyUp(OIME_PIPE_ADDR, VK_SPACE);
                } else {
                    handled = true;
                }
                fetch_engine_snapshot(&snap);
            } else {
                /* Standard key dispatch: MUST read GetCommitTextUtf8 BEFORE KeyUp! */
                int32_t kd = pKeyDown(OIME_PIPE_ADDR, packed, GetTickCount64(), app);
                handled = (kd > 0);
                if (kd > 0) {
                    int32_t clen = pGetCommitTextUtf8(OIME_PIPE_ADDR, commit, (int32_t)sizeof(commit) - 1);
                    if (clen > 0) commit[clen] = '\0';
                }
                if (!is_modifier_vk(vk)) {
                    pKeyUp(OIME_PIPE_ADDR, packed);
                }
                fetch_engine_snapshot(&snap);
            }
            strncpy(g_last_preedit, snap.preedit, sizeof(g_last_preedit) - 1);
        }
        LeaveCriticalSection(&g_rpc_lock);

        StrBuf sb;
        sb_init(&sb, 2048);
        append_typing_result_json(&sb, req_id, handled, commit, &snap);
        emit_line(sb.data, sb.len);
        sb_free(&sb);
        return;
    }

    /* 9. select_candidate */
    if (strcmp(op, "select_candidate") == 0) {
        int64_t idx64 = 0;
        bool is_global = false;
        json_get_int64(line, "index", &idx64);
        json_get_bool(line, "global", &is_global);

        char commit[4096] = {0};
        EngineSnapshot snap;
        bool handled = false;

        EnterCriticalSection(&g_rpc_lock);
        EngineSnapshot before;
        fetch_engine_snapshot(&before);
        int ps = g_page_size > 0 ? g_page_size : DEFAULT_PAGE_SIZE;
        int target = is_global ? (int)idx64 : ((before.selection / ps) * ps + (int)idx64);
        if (before.cand_count > 0 && target >= 0 && target < before.cand_count) {
            step_ime_selection_locked(target, g_current_app);
            int32_t kd = pKeyDown(OIME_PIPE_ADDR, VK_SPACE, GetTickCount64(), g_current_app);
            handled = (kd > 0);
            if (kd > 0) {
                int32_t clen = pGetCommitTextUtf8(OIME_PIPE_ADDR, commit, (int32_t)sizeof(commit) - 1);
                if (clen > 0) commit[clen] = '\0';
            }
            pKeyUp(OIME_PIPE_ADDR, VK_SPACE);
        }
        fetch_engine_snapshot(&snap);
        strncpy(g_last_preedit, snap.preedit, sizeof(g_last_preedit) - 1);
        LeaveCriticalSection(&g_rpc_lock);

        StrBuf sb;
        sb_init(&sb, 1024);
        append_typing_result_json(&sb, req_id, handled, commit, &snap);
        emit_line(sb.data, sb.len);
        sb_free(&sb);
        return;
    }

    /* 10. page_next / page_prev */
    if (strcmp(op, "page_next") == 0 || strcmp(op, "page_prev") == 0) {
        bool is_next = (strcmp(op, "page_next") == 0);
        EngineSnapshot snap;
        bool handled = false;

        EnterCriticalSection(&g_rpc_lock);
        EngineSnapshot before;
        fetch_engine_snapshot(&before);
        int ps = g_page_size > 0 ? g_page_size : DEFAULT_PAGE_SIZE;
        if (before.cand_count > 0) {
            int cur_page = before.selection / ps;
            int target_page = is_next ? (cur_page + 1) : (cur_page - 1);
            int total_pages = (before.cand_count + ps - 1) / ps;
            if (target_page >= 0 && target_page < total_pages) {
                step_ime_selection_locked(target_page * ps, g_current_app);
                handled = true;
            }
        }
        fetch_engine_snapshot(&snap);
        LeaveCriticalSection(&g_rpc_lock);

        StrBuf sb;
        sb_init(&sb, 1024);
        append_typing_result_json(&sb, req_id, handled, "", &snap);
        emit_line(sb.data, sb.len);
        sb_free(&sb);
        return;
    }

    /* 11. reset */
    if (strcmp(op, "reset") == 0) {
        EngineSnapshot snap;
        EnterCriticalSection(&g_rpc_lock);
        fetch_engine_snapshot(&snap);
        if (snap.preedit[0] != '\0' || snap.cand_count > 0) {
            pKeyDown(OIME_PIPE_ADDR, VK_ESCAPE, GetTickCount64(), g_current_app);
            pKeyUp(OIME_PIPE_ADDR, VK_ESCAPE);
        }
        g_page = 0;
        g_last_preedit[0] = '\0';
        fetch_engine_snapshot(&snap);
        LeaveCriticalSection(&g_rpc_lock);

        StrBuf sb;
        sb_init(&sb, 512);
        append_typing_result_json(&sb, req_id, true, "", &snap);
        emit_line(sb.data, sb.len);
        sb_free(&sb);
        return;
    }

    /* 12. voice_start */
    if (strcmp(op, "voice_start") == 0) {
        char sid[128] = {0};
        if (!json_get_string(line, "session_id", sid, sizeof(sid)) || !sid[0]) {
            snprintf(sid, sizeof(sid), "v-%llu", (unsigned long long)GetTickCount64());
        }

        ensure_foreground_hwnd();
        int32_t vstate = 0;
        EnterCriticalSection(&g_rpc_lock);
        pSetUIElementShowState(OIME_PIPE_ADDR, 0);
        if (pFocusInEx) {
            pFocusInEx(OIME_PIPE_ADDR, g_current_app, (uint64_t)(uintptr_t)g_hwnd);
        } else if (pFocusIn) {
            pFocusIn(OIME_PIPE_ADDR, g_current_app);
        }
        if (pSimpleMessageEx) {
            pSimpleMessageEx(OIME_PIPE_ADDR, MSG_VOICE_START, 0, 0, g_current_app);
        } else {
            pSimpleMessage(OIME_PIPE_ADDR, MSG_VOICE_START, 0, 0);
        }
        Sleep(25);
        if (pSimpleMessageEx) {
            pSimpleMessageEx(OIME_PIPE_ADDR, MSG_VOICE_WAVE, 0, 0, g_current_app);
        } else {
            pSimpleMessage(OIME_PIPE_ADDR, MSG_VOICE_WAVE, 0, 0);
        }
        vstate = pSimpleMessage(OIME_PIPE_ADDR, MSG_VOICE_STATE, 0, 0);

        strncpy(g_voice_session_id, sid, sizeof(g_voice_session_id) - 1);
        g_voice_last_partial[0] = '\0';
        g_voice_start_ms = GetTickCount64();
        g_voice_stop_ms = 0;
        g_voice_stopping = false;
        g_voice_committed = false;
        g_voice_active = true;
        SetEvent(g_voice_wake_evt);
        LeaveCriticalSection(&g_rpc_lock);

        StrBuf sb;
        sb_init(&sb, 192);
        sb_append(&sb, "{\"id\":");
        sb_append_uint64(&sb, req_id);
        sb_append(&sb, ",\"ok\":true,\"session_id\":");
        sb_append_json_str(&sb, sid);
        sb_append(&sb, ",\"voice_state\":");
        sb_append_int64(&sb, vstate);
        sb_append(&sb, ",\"voice_active\":true}");
        emit_line(sb.data, sb.len);
        sb_free(&sb);
        return;
    }

    /* 13. voice_stop */
    if (strcmp(op, "voice_stop") == 0) {
        EnterCriticalSection(&g_rpc_lock);
        if (pSimpleMessageEx) {
            pSimpleMessageEx(OIME_PIPE_ADDR, MSG_VOICE_STOP, 0, 0, g_current_app);
        } else {
            pSimpleMessage(OIME_PIPE_ADDR, MSG_VOICE_STOP, 0, 0);
        }
        if (g_voice_active) {
            g_voice_stopping = true;
            g_voice_stop_ms = GetTickCount64();
            SetEvent(g_voice_wake_evt);
        }
        LeaveCriticalSection(&g_rpc_lock);

        StrBuf sb;
        sb_init(&sb, 128);
        sb_append(&sb, "{\"id\":");
        sb_append_uint64(&sb, req_id);
        sb_append(&sb, ",\"ok\":true,\"voice_stopping\":true}");
        emit_line(sb.data, sb.len);
        sb_free(&sb);
        return;
    }

    /* 14. voice_cancel */
    if (strcmp(op, "voice_cancel") == 0) {
        char sid[128] = {0};
        EnterCriticalSection(&g_rpc_lock);
        if (pSimpleMessageEx) {
            pSimpleMessageEx(OIME_PIPE_ADDR, MSG_VOICE_CANCEL, 0, 0, g_current_app);
        } else {
            pSimpleMessage(OIME_PIPE_ADDR, MSG_VOICE_CANCEL, 0, 0);
        }
        strncpy(sid, g_voice_session_id, sizeof(sid) - 1);
        g_voice_active = false;
        g_voice_stopping = false;
        g_voice_last_partial[0] = '\0';
        LeaveCriticalSection(&g_rpc_lock);

        StrBuf sb;
        sb_init(&sb, 128);
        sb_append(&sb, "{\"id\":");
        sb_append_uint64(&sb, req_id);
        sb_append(&sb, ",\"ok\":true}");
        emit_line(sb.data, sb.len);
        sb_free(&sb);

        if (sid[0]) {
            StrBuf ev;
            sb_init(&ev, 160);
            sb_append(&ev, "{\"event\":\"voice_done\",\"session_id\":");
            sb_append_json_str(&ev, sid);
            sb_append(&ev, ",\"cancelled\":true}");
            emit_line(ev.data, ev.len);
            sb_free(&ev);
        }
        return;
    }

    /* 15. settings_rpc */
    if (strcmp(op, "settings_rpc") == 0) {
        char method[128] = {0};
        char req_id_str[64] = {0};
        if (!json_get_string(line, "method", method, sizeof(method)) || !method[0]) {
            send_error(req_id, "missing_method", "settings_rpc requires method");
            return;
        }
        if (!json_get_string(line, "request_id", req_id_str, sizeof(req_id_str)) || !req_id_str[0]) {
            snprintf(req_id_str, sizeof(req_id_str), "br-%llu", (unsigned long long)req_id);
        }

        const char *ps = NULL, *pe = NULL;
        bool has_payload = json_find_key(line, "payload", &ps, &pe);

        StrBuf req;
        sb_init(&req, 512);
        sb_append(&req, "{\"requestId\":");
        sb_append_json_str(&req, req_id_str);
        sb_append(&req, ",\"method\":");
        sb_append_json_str(&req, method);
        sb_append(&req, ",\"payload\":");
        if (has_payload && ps && pe > ps) {
            sb_append_n(&req, ps, (size_t)(pe - ps));
        } else {
            sb_append(&req, "{}");
        }
        sb_append_char(&req, '}');

        char* resp_raw = NULL;
        uint32_t resp_len = 0;
        DWORD win_err = 0;
        int rc = call_settings_pipe(req.data, &resp_raw, &resp_len, &win_err);
        sb_free(&req);

        if (rc != 0 || !resp_raw) {
            char emsg[128];
            snprintf(emsg, sizeof(emsg), "settings-rpc pipe failed rc=%d err=%lu", rc, (unsigned long)win_err);
            send_error(req_id, "settings_rpc_failed", emsg);
            return;
        }

        /* Trim trailing CR/LF and sanitize any embedded newlines so NDJSON stays single-line */
        while (resp_len > 0 && (resp_raw[resp_len - 1] == '\n' || resp_raw[resp_len - 1] == '\r')) {
            resp_len--;
        }
        for (uint32_t i = 0; i < resp_len; i++) {
            if (resp_raw[i] == '\n' || resp_raw[i] == '\r') {
                resp_raw[i] = ' ';
            }
        }

        StrBuf sb;
        sb_init(&sb, resp_len + 64);
        sb_append(&sb, "{\"id\":");
        sb_append_uint64(&sb, req_id);
        sb_append(&sb, ",\"ok\":true,\"response\":");
        sb_append_n(&sb, resp_raw, resp_len);
        sb_append_char(&sb, '}');
        emit_line(sb.data, sb.len);
        sb_free(&sb);
        free(resp_raw);
        return;
    }

    /* 16. account_store */
    if (strcmp(op, "account_store") == 0) {
        if (!pStoreOpen || !pStoreExecute || !pStoreClose) {
            send_error(req_id, "native_runtime_unavailable", "DoubaoIme.Settings.NativeRuntime.dll not loaded");
            return;
        }
        const char *rs = NULL, *re = NULL;
        char* req_alloc = NULL;
        const char* req_ptr = NULL;
        uint32_t req_len = 0;

        if (json_find_key(line, "request", &rs, &re) && re > rs) {
            if (*rs == '"') {
                size_t cap = (size_t)(re - rs) + 16;
                req_alloc = (char*)malloc(cap);
                if (!req_alloc || !json_unescape_string(rs, re, req_alloc, cap)) {
                    free(req_alloc);
                    send_error(req_id, "invalid_request", "failed to decode request string");
                    return;
                }
                req_ptr = req_alloc;
                req_len = (uint32_t)strlen(req_alloc);
            } else {
                req_ptr = rs;
                req_len = (uint32_t)(re - rs);
            }
        } else {
            req_ptr = "{\"abi\":1,\"op\":\"read\"}";
            req_len = (uint32_t)strlen(req_ptr);
        }

        if (!g_store_buf) {
            g_store_buf = (char*)malloc(ACCOUNT_STORE_BUF_CAP);
        }
        if (!g_store_buf) {
            free(req_alloc);
            send_error(req_id, "oom", "failed to allocate 4MiB account_store buffer");
            return;
        }

        void* handle = NULL;
        int32_t ro = pStoreOpen(NULL, &handle);
        if (ro != 0 || !handle) {
            free(req_alloc);
            char emsg[96];
            snprintf(emsg, sizeof(emsg), "account_store_open failed rc=%d", ro);
            send_error(req_id, "account_store_open_failed", emsg);
            return;
        }

        uint32_t out_len = 0;
        int32_t re_code = pStoreExecute(handle, req_ptr, req_len, g_store_buf, ACCOUNT_STORE_BUF_CAP, &out_len);
        pStoreClose(handle);
        free(req_alloc);

        StrBuf sb;
        sb_init(&sb, out_len + 128);
        sb_append(&sb, "{\"id\":");
        sb_append_uint64(&sb, req_id);
        sb_append(&sb, ",\"ok\":");
        sb_append(&sb, (re_code == 0) ? "true" : "false");
        sb_append(&sb, ",\"code\":");
        sb_append_int64(&sb, re_code);
        sb_append(&sb, ",\"response\":");
        if (re_code == 0 && out_len > 0 && out_len < ACCOUNT_STORE_BUF_CAP) {
            /* Trim trailing newlines/whitespace */
            while (out_len > 0 && (g_store_buf[out_len - 1] == '\n' || g_store_buf[out_len - 1] == '\r')) {
                out_len--;
            }
            sb_append_n(&sb, g_store_buf, out_len);
        } else {
            sb_append(&sb, "null");
        }
        sb_append_char(&sb, '}');
        emit_line(sb.data, sb.len);
        sb_free(&sb);
        return;
    }

    /* 17. account_meta */
    if (strcmp(op, "account_meta") == 0) {
        if (!g_hNative) {
            send_error(req_id, "native_runtime_unavailable", "DoubaoIme.Settings.NativeRuntime.dll not loaded");
            return;
        }
        if (!g_applog_inited && pInitApplog) {
            pInitApplog();
            g_applog_inited = true;
        }
        char did[256] = {0}, app_id[64] = {0}, app_ver[64] = {0}, channel[64] = {0};
        if (pTryGetDeviceId) pTryGetDeviceId(did, sizeof(did));
        if (!did[0] && pGetDeviceId) pGetDeviceId(did, sizeof(did));
        if (pGetAccountConfig) {
            pGetAccountConfig(0, app_id, sizeof(app_id));
            pGetAccountConfig(1, app_ver, sizeof(app_ver));
            pGetAccountConfig(2, channel, sizeof(channel));
        }
        int32_t bdms = pBdmsStatus ? pBdmsStatus() : -1;

        StrBuf sb;
        sb_init(&sb, 512);
        sb_append(&sb, "{\"id\":");
        sb_append_uint64(&sb, req_id);
        sb_append(&sb, ",\"ok\":true,\"device_id\":");
        sb_append_json_str(&sb, did);
        sb_append(&sb, ",\"app_id\":");
        sb_append_json_str(&sb, app_id[0] ? app_id : "685343");
        sb_append(&sb, ",\"app_version\":");
        sb_append_json_str(&sb, app_ver[0] ? app_ver : "1.2.2");
        sb_append(&sb, ",\"channel\":");
        sb_append_json_str(&sb, channel[0] ? channel : "release");
        sb_append(&sb, ",\"bdms_status\":");
        sb_append_int64(&sb, bdms);
        sb_append_char(&sb, '}');
        emit_line(sb.data, sb.len);
        sb_free(&sb);
        return;
    }

    /* 18. account_sign (graceful BDMS degradation) */
    if (strcmp(op, "account_sign") == 0) {
        int32_t bdms = (g_hNative && pBdmsStatus) ? pBdmsStatus() : -1;
        StrBuf sb;
        sb_init(&sb, 160);
        sb_append(&sb, "{\"id\":");
        sb_append_uint64(&sb, req_id);
        sb_append(&sb, ",\"ok\":true,\"headers\":{},\"degraded\":true,\"bdms_status\":");
        sb_append_int64(&sb, bdms);
        sb_append_char(&sb, '}');
        emit_line(sb.data, sb.len);
        sb_free(&sb);
        return;
    }

    /* 19. smart_organize (official ImeService.exe --test-smart-organize via UTF-16 CreateProcessW) */
    if (strcmp(op, "smart_organize") == 0) {
        char text_utf8[8192] = {0};
        if (!json_get_string(line, "text", text_utf8, sizeof(text_utf8)) || !text_utf8[0]) {
            send_error(req_id, "missing_text", "smart_organize requires non-empty text");
            return;
        }
        char cleaned[8192];
        size_t co = 0;
        for (size_t i = 0; text_utf8[i] && co + 4 < sizeof(cleaned); i++) {
            unsigned char c = (unsigned char)text_utf8[i];
            if (c == '"') { cleaned[co++] = '\''; }
            else if (c == '\r' || c == '\n') { cleaned[co++] = ' '; }
            else { cleaned[co++] = (char)c; }
        }
        cleaned[co] = '\0';

        int wlen = MultiByteToWideChar(CP_UTF8, 0, cleaned, -1, NULL, 0);
        wchar_t* wtext = (wchar_t*)malloc((size_t)(wlen + 8) * sizeof(wchar_t));
        wchar_t* cmdline = (wchar_t*)malloc((size_t)(wlen + MAX_PATH * 4 + 256) * sizeof(wchar_t));
        if (!wtext || !cmdline) {
            free(wtext); free(cmdline);
            send_error(req_id, "oom", "failed to allocate smart_organize command buffer");
            return;
        }
        MultiByteToWideChar(CP_UTF8, 0, cleaned, -1, wtext, wlen);

        wchar_t exe_path[MAX_PATH * 2];
        _snwprintf(exe_path, MAX_PATH * 2, L"%ls\\ImeService.exe", g_version_dir);
        _snwprintf(cmdline, (size_t)(wlen + MAX_PATH * 4 + 250),
                   L"\"%ls\" --test-smart-organize --result-timeout-ms 12000 --text \"%ls\"",
                   exe_path, wtext);
        free(wtext);

        SECURITY_ATTRIBUTES sa;
        ZeroMemory(&sa, sizeof(sa));
        sa.nLength = sizeof(sa);
        sa.bInheritHandle = TRUE;

        HANDLE hRead = NULL, hWrite = NULL;
        if (!CreatePipe(&hRead, &hWrite, &sa, 65536)) {
            free(cmdline);
            send_error(req_id, "pipe_failed", "CreatePipe failed");
            return;
        }
        SetHandleInformation(hRead, HANDLE_FLAG_INHERIT, 0);

        STARTUPINFOW si;
        PROCESS_INFORMATION pi;
        ZeroMemory(&si, sizeof(si));
        ZeroMemory(&pi, sizeof(pi));
        si.cb = sizeof(si);
        si.dwFlags = STARTF_USESTDHANDLES | STARTF_USESHOWWINDOW;
        si.wShowWindow = SW_HIDE;
        si.hStdOutput = hWrite;
        si.hStdError = hWrite;

        uint64_t t0 = GetTickCount64();
        BOOL ok_proc = CreateProcessW(
            exe_path, cmdline, NULL, NULL, TRUE,
            CREATE_NO_WINDOW, NULL, g_version_dir, &si, &pi
        );
        CloseHandle(hWrite);
        free(cmdline);

        if (!ok_proc) {
            CloseHandle(hRead);
            send_error(req_id, "spawn_failed", "CreateProcessW ImeService.exe failed");
            return;
        }

        StrBuf out;
        sb_init(&out, 4096);
        char rbuf[4096];
        DWORD nread = 0;
        while (ReadFile(hRead, rbuf, sizeof(rbuf), &nread, NULL) && nread > 0) {
            if (out.len + nread < 256 * 1024) {
                sb_append_n(&out, rbuf, nread);
            }
        }
        WaitForSingleObject(pi.hProcess, 15000);
        CloseHandle(pi.hThread);
        CloseHandle(pi.hProcess);
        CloseHandle(hRead);
        uint64_t elapsed = GetTickCount64() - t0;

        char parsed_result[8192] = {0};
        bool no_rewrite = (strstr(out.data, "no_rewrite=1") != NULL);
        bool verdict_ok = (strstr(out.data, "\nverdict=SUCCESS") != NULL || strstr(out.data, "verdict=SUCCESS") != NULL);
        /* Match line-anchored "\nresult=" (never mid-line "init result=true") */
        const char* rp = NULL;
        const char* scan = out.data;
        while ((scan = strstr(scan, "\nresult=")) != NULL) {
            rp = scan + 8;
            scan += 8;
        }
        if (!rp && strncmp(out.data, "result=", 7) == 0) {
            rp = out.data + 7;
        }
        if (rp) {
            const char* end = rp;
            while (*end) {
                if (*end == '\n') {
                    const char* nxt = end + 1;
                    if (strncmp(nxt, "[", 1) == 0 || strncmp(nxt, "verdict=", 8) == 0) {
                        break;
                    }
                }
                end++;
            }
            size_t rlen = (size_t)(end - rp);
            while (rlen > 0 && (rp[rlen - 1] == '\r' || rp[rlen - 1] == '\n')) rlen--;
            if (rlen >= sizeof(parsed_result)) rlen = sizeof(parsed_result) - 1;
            memcpy(parsed_result, rp, rlen);
            parsed_result[rlen] = '\0';
        }
        sb_free(&out);

        StrBuf sb;
        sb_init(&sb, 1024);
        sb_append(&sb, "{\"id\":");
        sb_append_uint64(&sb, req_id);
        sb_append(&sb, ",\"ok\":");
        sb_append(&sb, (verdict_ok || parsed_result[0] || no_rewrite) ? "true" : "false");
        sb_append(&sb, ",\"result\":");
        sb_append_json_str(&sb, parsed_result[0] ? parsed_result : text_utf8);
        sb_append(&sb, ",\"no_rewrite\":");
        sb_append(&sb, (no_rewrite && !parsed_result[0]) ? "true" : "false");
        sb_append(&sb, ",\"elapsed_ms\":");
        sb_append_uint64(&sb, elapsed);
        sb_append_char(&sb, '}');
        emit_line(sb.data, sb.len);
        sb_free(&sb);
        return;
    }

    send_error(req_id, "unknown_op", op);
}

/* --------------------------------------------------------------------------
 * Main Entry Point
 * -------------------------------------------------------------------------- */

int main(void) {
    _setmode(_fileno(stdin), _O_BINARY);
    _setmode(_fileno(stdout), _O_BINARY);
    setvbuf(stdout, NULL, _IONBF, 0);

    InitializeCriticalSection(&g_stdout_lock);
    InitializeCriticalSection(&g_rpc_lock);

    g_hwnd_ready_evt = CreateEventW(NULL, TRUE, FALSE, NULL);
    g_voice_wake_evt = CreateEventW(NULL, FALSE, FALSE, NULL);
    g_gui_thread = CreateThread(NULL, 0, gui_thread_proc, NULL, 0, NULL);
    if (g_hwnd_ready_evt) {
        WaitForSingleObject(g_hwnd_ready_evt, 3000);
    }

    wchar_t ver_dir[MAX_PATH * 2];
    get_version_dir(ver_dir, MAX_PATH * 2);
    wcsncpy(g_version_dir, ver_dir, MAX_PATH * 2 - 1);

    if (!init_doubao_dlls(ver_dir)) {
        StrBuf sb;
        sb_init(&sb, 256);
        sb_append(&sb, "{\"event\":\"fatal\",\"error\":\"dll_load_failed\",\"last_error\":");
        sb_append_uint64(&sb, (uint64_t)GetLastError());
        sb_append_char(&sb, '}');
        emit_line(sb.data, sb.len);
        sb_free(&sb);
        return 1;
    }

    if (!connect_to_ime_service(20000)) {
        StrBuf sb;
        sb_init(&sb, 160);
        sb_append(&sb, "{\"event\":\"fatal\",\"error\":\"ime_service_unreachable\"}");
        emit_line(sb.data, sb.len);
        sb_free(&sb);
        return 2;
    }

    /* Read initial input states */
    int32_t s1 = 1, s2 = 0, s3 = 0, s4 = 1;
    EnterCriticalSection(&g_rpc_lock);
    pGetInputState(OIME_PIPE_ADDR, 1, &s1);
    pGetInputState(OIME_PIPE_ADDR, 2, &s2);
    pGetInputState(OIME_PIPE_ADDR, 3, &s3);
    pGetInputState(OIME_PIPE_ADDR, 4, &s4);
    LeaveCriticalSection(&g_rpc_lock);

    g_voice_thread = CreateThread(NULL, 0, voice_poller_thread, NULL, 0, NULL);

    /* Emit ready banner */
    {
        StrBuf sb;
        sb_init(&sb, 256);
        sb_append(&sb, "{\"event\":\"ready\",\"ok\":true,\"is_chinese\":");
        sb_append(&sb, s1 ? "true" : "false");
        sb_append(&sb, ",\"is_fullshape\":");
        sb_append(&sb, s2 ? "true" : "false");
        sb_append(&sb, ",\"is_traditional\":");
        sb_append(&sb, s3 ? "true" : "false");
        sb_append(&sb, ",\"is_ch_punct\":");
        sb_append(&sb, s4 ? "true" : "false");
        sb_append(&sb, ",\"native_runtime\":");
        sb_append(&sb, g_hNative ? "true" : "false");
        sb_append(&sb, ",\"pid\":");
        sb_append_uint64(&sb, (uint64_t)GetCurrentProcessId());
        sb_append_char(&sb, '}');
        emit_line(sb.data, sb.len);
        sb_free(&sb);
    }

    /* NDJSON stdin reader loop */
    char* line = (char*)malloc(MAX_LINE_BYTES);
    if (!line) return 3;

    while (InterlockedCompareExchange(&g_running, 1, 1)) {
        size_t pos = 0;
        int ch;
        bool eof = false;
        while ((ch = fgetc(stdin)) != EOF) {
            if (ch == '\n') break;
            if (ch == '\r') continue;
            if (pos + 1 < MAX_LINE_BYTES) {
                line[pos++] = (char)ch;
            }
        }
        if (ch == EOF) eof = true;
        line[pos] = '\0';
        if (pos > 0) {
            handle_command(line);
        }
        if (eof) break;
    }

    free(line);
    InterlockedExchange(&g_running, 0);
    if (g_voice_wake_evt) SetEvent(g_voice_wake_evt);
    if (g_voice_thread) {
        WaitForSingleObject(g_voice_thread, 2000);
        CloseHandle(g_voice_thread);
    }

    EnterCriticalSection(&g_rpc_lock);
    if (pFocusOut) pFocusOut(OIME_PIPE_ADDR);
    if (g_rpcClient && pDestroyRpcClient) {
        pDestroyRpcClient(g_rpcClient);
        g_rpcClient = NULL;
    }
    LeaveCriticalSection(&g_rpc_lock);

    if (g_hwnd) PostMessageW(g_hwnd, WM_QUIT, 0, 0);
    if (g_gui_thread) {
        WaitForSingleObject(g_gui_thread, 1500);
        CloseHandle(g_gui_thread);
    }
    if (g_hwnd_ready_evt) CloseHandle(g_hwnd_ready_evt);
    if (g_voice_wake_evt) CloseHandle(g_voice_wake_evt);
    free(g_store_buf);

    DeleteCriticalSection(&g_rpc_lock);
    DeleteCriticalSection(&g_stdout_lock);
    return 0;
}
