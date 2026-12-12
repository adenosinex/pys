/**
 * AppDB 同源 SDK（第 9 节）
 *
 * 对外仅暴露 4 个方法：AppDB.list / create / update / remove。
 * - 自动读取 <meta name="apphub-project" content="<slug>">
 * - 双模式无感切换：
 *   1) 已发布页面：直接同源 fetch 调 lightapi (/api/db/<slug>/<table>)
 *   2) 控制台沙箱预览（无 allow-same-origin，origin === 'null' 或带 apphub-preview meta）：
 *      自动走 postMessage 经控制台父窗口代发，作用域由父窗口锁定。
 */
(function (global) {
  "use strict";

  function getMeta(name) {
    if (typeof document === "undefined") return "";
    var el = document.querySelector('meta[name="' + name + '"]');
    return el ? (el.getAttribute("content") || "").trim() : "";
  }

  function isPreviewMode() {
    if (getMeta("apphub-preview") === "1") return true;
    try {
      return global.origin === "null" || (global.location && global.location.protocol === "about:");
    } catch (_e) {
      return true;
    }
  }

  var pending = Object.create(null);
  var seq = 0;

  if (typeof global.addEventListener === "function") {
    global.addEventListener("message", function (ev) {
      var msg = ev && ev.data;
      if (!msg || msg.type !== "apphub-db-response" || !msg.reqId) return;
      var entry = pending[msg.reqId];
      if (!entry) return;
      delete pending[msg.reqId];
      if (entry.timer) clearTimeout(entry.timer);
      if (msg.ok) entry.resolve(msg.data);
      else entry.reject(new Error(msg.error || "AppDB 预览代理请求失败"));
    });
  }

  function callViaProxy(action, table, payload, id) {
    return new Promise(function (resolve, reject) {
      var reqId = "apphub_" + Date.now() + "_" + (++seq);
      var timer = setTimeout(function () {
        if (pending[reqId]) {
          delete pending[reqId];
          reject(new Error("AppDB 预览代理请求超时"));
        }
      }, 15000);
      pending[reqId] = { resolve: resolve, reject: reject, timer: timer };
      global.parent.postMessage(
        {
          type: "apphub-db-request",
          reqId: reqId,
          slug: getMeta("apphub-project"),
          action: action,
          table: table,
          payload: payload || null,
          id: id || null,
        },
        "*"
      );
    });
  }

  async function callDirect(action, table, payload, id) {
    var slug = getMeta("apphub-project");
    if (!slug) throw new Error("缺少 <meta name='apphub-project'> 项目标识");
    // 已发布页面住在 html.shoc.zin7.de，数据接口在 ai 域：部署时注入
    // <meta name="apphub-api-base" content="https://ai.shoc.zin7.de/web/aigen">；
    // 无该 meta 时走同源相对路径（控制台/同域场景）。
    var apiBase = getMeta("apphub-api-base").replace(/\/$/, "");
    var base = apiBase + "/api/db/" + encodeURIComponent(slug) + "/" + encodeURIComponent(table);
    var url = base;
    var method = "POST";
    var body = undefined;

    if (action === "list") {
      url = base + "/query";
      method = "POST";
      body = JSON.stringify(payload || {});
    } else if (action === "create") {
      method = "POST";
      body = JSON.stringify(payload || {});
    } else if (action === "update") {
      url = base + "/" + encodeURIComponent(id);
      method = "PATCH";
      body = JSON.stringify(payload || {});
    } else if (action === "remove") {
      url = base + "/" + encodeURIComponent(id);
      method = "DELETE";
    } else {
      throw new Error("未知 AppDB 操作: " + action);
    }

    var resp = await global.fetch(url, {
      method: method,
      credentials: "same-origin",
      headers: body !== undefined ? { "Content-Type": "application/json" } : {},
      body: body,
    });
    var data = await resp.json().catch(function () {
      return {};
    });
    if (!resp.ok) {
      throw new Error(data.detail || "AppDB 请求失败: HTTP " + resp.status);
    }
    return data;
  }

  function dispatch(action, table, payload, id) {
    if (!table || typeof table !== "string") {
      return Promise.reject(new Error("AppDB 表名必须是非空字符串"));
    }
    return isPreviewMode()
      ? callViaProxy(action, table, payload, id)
      : callDirect(action, table, payload, id);
  }

  global.AppDB = {
    list: function (table, opts) {
      return dispatch("list", table, opts || {}, null);
    },
    create: function (table, data) {
      return dispatch("create", table, data || {}, null);
    },
    update: function (table, id, data) {
      return dispatch("update", table, data || {}, id);
    },
    remove: function (table, id) {
      return dispatch("remove", table, null, id);
    },
  };
})(typeof window !== "undefined" ? window : globalThis);
