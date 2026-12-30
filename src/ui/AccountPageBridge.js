(function () {
    "use strict";
    if (window.__flow_sdk_jsb_installed) {
        return;
    }
    window.__flow_sdk_jsb_installed = true;
    window.flow_sdk_aid = __ACCOUNT_AID__;

    // SDK agreement spans share a label with the checkbox. Cancel label activation
    // outside the checkbox, while letting the SDK's link handler open its configured URL.
    document.addEventListener("click", function (event) {
        if (!/^\/flow-account\/pc-sdk-login(?:\/|$)/.test(location.pathname)) return;
        var target = event.target instanceof Element ? event.target : event.target.parentElement;
        var label = target && target.closest("label");
        if (!label || !label.querySelector(".login-modal-agreement-link")) return;
        var checkbox = label.querySelector('[role="checkbox"], input[type="checkbox"]');
        if (checkbox && !checkbox.contains(target)) event.preventDefault();
    }, true);

    // The SDK uses prefers-color-scheme and data-theme. Follow the native profile
    // preference without changing its page structure or account callbacks.
    var themeMedia = window.matchMedia("(prefers-color-scheme: dark)");
    function updateTheme() {
        if (!document.documentElement) return;
        var dark = themeMedia.matches;
        document.documentElement.setAttribute("data-theme", dark ? "dark" : "light");
        document.documentElement.style.colorScheme = dark ? "dark" : "light";
        document.documentElement.style.setProperty("--flow-account-close-color", dark ? "rgba(255,255,255,.9)" : "rgba(0,0,0,.9)");
        document.documentElement.style.setProperty("--flow-account-close-hover", dark ? "rgba(255,255,255,.04)" : "rgba(0,0,0,.04)");
        document.documentElement.style.setProperty("--flow-account-close-pressed", dark ? "rgba(255,255,255,.08)" : "rgba(0,0,0,.08)");
    }
    window.__flow_account_update_theme = updateTheme;
    themeMedia.addEventListener("change", updateTheme);
    document.addEventListener("DOMContentLoaded", updateTheme);
    updateTheme();

    // Management subpages share a clipped html/body shell. Some (notably edit-profile)
    // outgrow its viewport without their own scroller. Nested page scrollers still work.
    function updateManagementLayout() {
        if (!document.head) { return; }
        if (!document.getElementById("flow-account-font")) {
            var font = document.createElement("style");
            font.id = "flow-account-font";
            font.textContent = "html,body,input,button,select,textarea,#root * { font-family: 'Microsoft YaHei UI', 'Microsoft YaHei', sans-serif !important; }";
            document.head.appendChild(font);
        }
        if (window === window.top && document.body && !document.getElementById("flow-account-close")) {
            var closeStyle = document.createElement("style");
            closeStyle.textContent = "#flow-account-close{position:fixed;right:0;top:0;width:44px;height:44px;border:0;padding:7px;background:transparent;cursor:pointer;z-index:2147483647}#flow-account-close span{display:flex;align-items:center;justify-content:center;width:30px;height:30px;border-radius:8px;color:var(--flow-account-close-color)}#flow-account-close svg{display:block;flex:none;width:10px;height:10px}#flow-account-close:hover span{background:var(--flow-account-close-hover)}#flow-account-close:active span{background:var(--flow-account-close-pressed)}";
            document.head.appendChild(closeStyle);
            var close = document.createElement("button");
            close.id = "flow-account-close";
            close.type = "button";
            close.setAttribute("aria-label", "\u5173\u95ed");
            // Match the native close glyph. A font's multiplication sign follows its
            // baseline and is not visually centered by flex alignment.
            close.innerHTML = "<span aria-hidden='true'><svg viewBox='0 0 10 10' focusable='false'><path d='M1 1L9 9M9 1L1 9' fill='none' stroke='currentColor' stroke-width='1.2' stroke-linecap='round'/></svg></span>";
            close.addEventListener("click", function () {
                close.disabled = true;
                window.flow_sdk_jsb.closeModal().catch(function () { close.disabled = false; });
            });
            document.body.appendChild(close);
        }
        var style = document.getElementById("flow-account-management-scroll");
        var management = /^\/flow-account\/setting-flow-pc-sdk(?:\/|$)/.test(location.pathname);
        if (management && !style) {
            style = document.createElement("style");
            style.id = "flow-account-management-scroll";
            style.textContent = "#root { overflow-y: auto !important; overflow-x: hidden !important; }" +
                "html, body, #root, #root * { scrollbar-width: none !important; }" +
                "html::-webkit-scrollbar, body::-webkit-scrollbar, #root::-webkit-scrollbar, #root *::-webkit-scrollbar { display: none !important; width: 0 !important; height: 0 !important; }";
            document.head.appendChild(style);
        }
        if (style) { style.disabled = !management; }
    }
    window.__flow_account_update_layout = updateManagementLayout;
    document.addEventListener("DOMContentLoaded", updateManagementLayout);
    updateManagementLayout();

    var documentId = Array.from(crypto.getRandomValues(new Uint32Array(4))).join("-");
    var callbacks = Object.create(null);
    var nextId = 0;
    var outstanding = 0;
    var native = window.chrome.webview;

    native.addEventListener("message", function (event) {
        var result = event.data;
        if (!result || result.bridge !== "flow-account" || result.document !== documentId) {
            return;
        }
        var callback = callbacks[result.id];
        if (!callback) {
            return;
        }
        delete callbacks[result.id];
        outstanding -= 1;
        clearTimeout(callback.timer);
        if (result.success) {
            callback.resolve(result.payload);
        } else {
            callback.reject(result.payload);
        }
        // closeModal waits for this acknowledgement before hiding the window.
        if (result.close) {
            native.postMessage({
                bridge: "flow-account",
                document: documentId,
                id: result.id,
                name: "__closeAck"
            });
        }
    });

    function invoke(name, params) {
        return new Promise(function (resolve, reject) {
            if (outstanding >= 64) {
                reject({ code: "BUSY", message: "Too many pending requests" });
                return;
            }
            var id = String(++nextId);
            var timer = setTimeout(function () {
                if (!callbacks[id]) {
                    return;
                }
                delete callbacks[id];
                outstanding -= 1;
                reject({ code: "TIMEOUT", message: "Native request timed out" });
            }, 30000);
            callbacks[id] = { resolve: resolve, reject: reject, timer: timer };
            outstanding += 1;
            native.postMessage({
                bridge: "flow-account",
                document: documentId,
                id: id,
                name: name,
                params: params || {}
            });
        });
    }

    window.flow_sdk_jsb = {
        getMetadata: function () { return invoke("getMetadata", {}); },
        setModalStyle: function (params) { return invoke("setModalStyle", params); },
        signRequest: function (params) { return invoke("signRequest", params); },
        request: function (params) { return invoke("request", params); },
        closeModal: function () { return invoke("closeModal", {}); },
        openUrlInBrowser: function (params) {
            return invoke("openUrlInBrowser", typeof params === "string" ? { url: params } : params);
        }
    };
}());
