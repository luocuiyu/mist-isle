"use strict";
const $ = (id) => document.getElementById(id);
const paths = {
  home: "M3 10l9-7 9 7v10H3z M9 20v-7h6v7",
  contacts: "M15 20v-2a6 5 0 0 0-12 0v2 M9 3a4 4 0 1 1 0 8 4 4 0 1 1 0-8 M16 4a4 4 0 0 1 0 7m1 3q5 1 4 6",
  ledger: "M6 3h12v18H6z M9 8h6M9 12h6M9 16h3",
  channels: "M10 14a5 5 0 0 0 7 0l3-3a5 5 0 0 0-7-7l-2 2 M14 10a5 5 0 0 0-7 0l-3 3a5 5 0 0 0 7 7l2-2",
  model: "M12 2l9 5v10l-9 5-9-5V7z M3 7l9 5 9-5M12 12v10",
  logs: "M3 4h18v16H3z M7 9l3 3-3 3m6 0h4",
  updates: "M4 12a8 8 0 1 0 8-8 9 9 0 0 0-7 3M4 3v5h5m3 0v8m-3-3 3 3 3-3",
  inbox: "M3 4h18v13H9l-5 4v-4H3z M7 9h10m-10 4h6",
  send: "M2 10l20-8-8 20-3-9z M11 13 22 2",
  tick: "M21 12a9 9 0 1 1-9-9q3 0 5 1 M8 11l4 4 9-10",
  clock: "M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0 M12 7v5l4 2",
  plus: "M5 12h14M12 5v14",
  go: "M5 12h14m-6-6 6 6-6 6",
  play: "M6 4v16l13-8z",
  stop: "M5 5h14v14H5z",
  refresh: "M4 12a8 8 0 1 0 8-8 9 9 0 0 0-7 3M4 3v5h5",
  tune: "M3 7h6m4 0h8M3 17h10m4 0h4M9 4h4v6H9zM13 14h4v6h-4z",
};
const icon = (k) =>
  k
    ? '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-linecap="round" stroke-linejoin="round" stroke-width="1.8"><path d="' +
      paths[k] +
      '"/></svg>'
    : "";
const esc = (x) => String(x ?? "").replace(/[&<>"']/g, (c) => "&#" + c.charCodeAt(0) + ";");
const pages = {
  home: "工作概览",
  contacts: "会话管理",
  ledger: "发送记录",
  channels: "通道连接",
  model: "模型与人设",
  logs: "服务日志",
  updates: "版本更新",
};
let page = "home",
  data,
  seq = 0,
  timer,
  busy = false;
const pending = new Map();
function rpc(action, params = {}) {
  return new Promise((resolve, reject) => {
    const id = ++seq;
    pending.set(id, { resolve, reject });
    window.webkit.messageHandlers.mist.postMessage(JSON.stringify({ id, action, params }));
  });
}
window.answer = ({ id, value, error }) => {
  const job = pending.get(id);
  pending.delete(id);
  if (job) error ? job.reject(new Error(error)) : job.resolve(value);
};
function toast(text) {
  clearTimeout(timer);
  $("toast").textContent = text;
  $("toast").hidden = false;
  timer = setTimeout(() => ($("toast").hidden = true), 5000);
}
const btn = (id, label, ico = "", cls = "") =>
  '<button type="button" class="' + cls + '" data-do="' + id + '">' + icon(ico) + label + "</button>";
const flat = (id, label) => btn(id, label, "", "flat");
const badge = (text, cls = "") => '<span class="badge ' + cls + '">' + esc(text) + "</span>";
const head = (title, action = "") => '<div class="row between"><h2>' + title + "</h2>" + action + "</div>";
const card = (s) => '<div class="panel">' + s + "</div>";
const line = (title, sub, actions = "", ico = "", col = "") =>
  '<div class="item">' +
  (ico ? '<span class="icon ' + col + '">' + icon(ico) + "</span>" : "") +
  '<div class="grow"><h3>' +
  esc(title) +
  "</h3><p>" +
  esc(sub) +
  "</p></div>" +
  actions +
  "</div>";
const field = (key, title, value = "", type = "text", placeholder = "") =>
  "<label>" +
  title +
  '<input autocomplete="off" id="' +
  key +
  '" type="' +
  type +
  '" placeholder="' +
  esc(placeholder) +
  '" value="' +
  esc(value) +
  '"></label>';
const toggle = (key, title, value) =>
  '<label class="row"><input type="checkbox" id="' +
  key +
  '" ' +
  (value ? "checked" : "") +
  ">" +
  title +
  "</label>";
const select = (key, title, value, opts) =>
  "<label>" +
  title +
  '<select id="' +
  key +
  '">' +
  Object.entries(opts)
    .map(([k, v]) => '<option value="' + k + '" ' + (value === k ? "selected" : "") + ">" + v + "</option>")
    .join("") +
  "</select></label>";
const buttons = () => '<div class="row end full">' + btn("save", "保存设置", "", "primary") + "</div>";
const groups = { home: "工作台", channels: "接入设置", logs: "系统" };
const maps = { wechat: "微信", qq: "QQ" },
  roles = { friend: "好友", owner: "主人", ordinary: "群聊 · 仅提及", free: "群聊 · 自由回复" };
const values = (keys) =>
  Object.fromEntries(
    keys.split(" ").map((k) => [k, $(k).type === "checkbox" ? $(k).checked : $(k).value.trim()]),
  );
const contactLine = (r, i) =>
  line(
    r.name || r.id,
    maps[r.channel] + "  ·  " + roles[r.role] + "  ·  " + r.id,
    flat("edit:" + i, "编辑") + flat("remove:" + i, "移除"),
  );
function clientLine(k) {
  const found = data.clients?.[k];
  return line(
    maps[k] + " Linux",
    found ? "已检测到客户端" : "尚未安装",
    btn((found ? "launch:" : "fetch:") + k, found ? "打开客户端" : "下载并打开安装包") +
      (found ? "" : flat("local:" + k, "本地安装包")) +
      flat("site:" + k, "官网"),
  );
}
function draw() {
  const { config: c, health: h, version, rows, update: u } = data,
    live = !!h;
  const nav = (k) =>
    '<button class="nav ' +
    (page === k ? "active" : "") +
    '" data-do="' +
    k +
    '">' +
    icon(k) +
    pages[k] +
    (k === "updates" && u.available ? " ●" : "") +
    "</button>";
  $("nav").innerHTML = Object.keys(pages)
    .map((k) => (groups[k] ? "<h3>" + groups[k] + "</h3>" : "") + nav(k))
    .join("");
  $("version").textContent = "v" + version;
  $("service").textContent = live ? "服务运行中" : "服务未启动";
  $("led").className = live ? "dot on" : "dot";
  $("title").textContent = pages[page];
  let actions = btn("refresh", "刷新", "refresh"),
    html = "";
  const stats = [
    ["inbox", "收到消息", "inbound"],
    ["send", "回复轮次", "turns"],
    ["tick", "已确认发送", "bubbles_confirmed"],
    ["clock", "待核对次数", "bubbles_uncertain"],
  ];
  const service = btn(
    "service",
    live ? "停止服务" : "启动服务",
    live ? "stop" : "play",
    live ? "" : "primary",
  );
  const channels = Object.keys(maps)
    .map((k) => {
      const connected = h?.[k],
        enabled = c[k];
      return line(
        maps[k],
        k === "qq" ? "OneBot 11" : c.mode === "native" ? "桌面直连" : "本地桥接",
        badge(
          !enabled ? "未启用" : connected ? "已连接" : live ? "等待连接" : "未启动",
          connected ? "good" : enabled ? "warn" : "",
        ),
        k === "qq" ? "channels" : "inbox",
        k === "wechat" ? "green" : "",
      );
    })
    .join("");
  const setup = [
    ["model", "配置模型", c.model || "填写接口和模型名称", !!c.model],
    ["channels", "连接消息通道", "选择微信或 QQ", c.wechat || c.qq],
    ["contacts", "添加会话", "指定允许回复的对象", c.contacts.length > 0],
  ];
  const next = setup.find((s) => !s[3]);
  if (page === "home") {
    actions = btn("refresh", "刷新", "refresh") + (live || next ? service : "");
    const hero = live ? "雾屿正在运行" : next ? "欢迎来到雾屿" : "准备好开始了";
    html =
      '<div class="hero"><small>MIST ISLE  /  控制中心</small><h2>' +
      hero +
      "</h2><p>" +
      (live
        ? "已配置 " + c.contacts.length + " 个会话，查看下方通道连接状态。"
        : next
          ? "从一个模型、一个通道和一位联系人开始。"
          : "启动服务后，雾屿将按会话规则回复。") +
      '</p><div class="row">' +
      (live
        ? btn("ledger", "查看发送记录", "go", "primary")
        : next
          ? btn(next[0], next[1], "go", "primary")
          : service) +
      btn("test", "测试模型") +
      "</div></div>";
    html +=
      '<div class="stats">' +
      stats
        .map(
          ([i, t, k]) =>
            '<div class="stat"><div class="label">' +
            icon(i) +
            t +
            "</div><strong>" +
            (h?.[k] ?? "—") +
            "</strong></div>",
        )
        .join("") +
      "</div>";
    html +=
      '<div class="grid">' +
      card(head("消息通道", flat("channels", "管理通道")) + channels) +
      card(
        head(next ? "初始设置" : "运行配置", flat("model", "模型设置")) +
          setup
            .map(
              ([k, t, sub, ok], i) =>
                '<div class="item"><div class="row">' +
                icon(ok ? "tick" : "clock") +
                esc(i === 0 && ok ? c.model : t) +
                "</div>" +
                flat(k, ok ? "已配置" : "去设置 →") +
                "</div>",
            )
            .join(""),
      ) +
      "</div>";
    html += card(head("最近发送", flat("ledger", "全部记录 →")) + ledger(rows.slice(0, 3)));
  } else if (page === "channels") {
    actions = btn("save", "保存设置", "", "primary");
    html = card(
      head("客户端安装向导") +
        "<p>优先使用已安装的客户端。按需从腾讯官网下载，系统安装器会请你确认。</p>" +
        clientLine("wechat") +
        clientLine("qq"),
    );
    html += card(
      head("微信", toggle("wechat", "启用微信", c.wechat)) +
        '<p>直连模式使用中文 Linux 微信桌面。请先登录，并为联系人设置唯一备注。</p><div class="forms">' +
        select("mode", "连接方式", c.mode, { native: "桌面直连 · AT-SPI", bridge: "兼容桥接 · HTTP" }) +
        field("alias", "群内自己的昵称", c.alias) +
        '<div class="full" id="bridge"><div class="forms">' +
        field("reader", "读取地址", c.reader) +
        field("writer", "发送地址", c.writer) +
        field("reader_key", "读取令牌", "", "password", hint(c.reader_key)) +
        field("writer_key", "发送令牌", "", "password", hint(c.writer_key)) +
        '</div></div><div class="row full">' +
        btn("probe", "检查桌面连接") +
        "</div></div>",
    );
    html += card(
      head("QQ", toggle("qq", "启用 QQ", c.qq)) +
        '<p>需要另行配置并登录本机 OneBot 11 正向 WebSocket 服务。仅安装 QQ 无法自动回复。</p><div class="forms">' +
        field("ws", "WebSocket 地址", c.ws) +
        field("token", "访问令牌", "", "password", hint(c.token)) +
        field("webui_key", "NapCat WebUI 令牌（可选）", "", "password", hint(c.webui_key)) +
        '<div class="row">' +
        btn("import-qq", "导入网关配置") +
        btn("qq-login", "扫码登录 QQ") +
        "</div></div><p>扫码仅适用于本机 NapCat WebUI（6099 端口）。登录后请保存通道设置，并检查工作概览中的连接状态。</p>",
    );
    html += card(
      head("启动方式") +
        line(
          "登录 Linux 时启动消息服务",
          "关闭控制台后仍可接收消息。",
          toggle("boot", "自动启动", data.boot),
        ),
    );
  } else if (page === "model") {
    actions = btn("test", "测试模型") + btn("save", "保存设置", "", "primary");
    html = card(
      head("模型接口") +
        '<p>支持本地及远程 OpenAI 兼容接口。云端模型会收到已启用会话的消息。</p><div class="forms">' +
        field("base", "接口地址", c.base, "url") +
        field("model", "模型名称", c.model, "text", "例如 qwen3:8b") +
        field("key", "API 密钥", "", "password", hint(c.key)) +
        field("quiet", "连续消息合并等待（毫秒）", c.quiet, "number") +
        toggle("clear_key", "清除已保存的密钥", false) +
        "</div>",
    );
    html += card(
      head("回复与记忆") +
        '<div class="forms"><label class="full">主人私聊人设<textarea id="persona">' +
        esc(c.persona) +
        '</textarea></label><label class="full">其他会话人设<textarea id="ordinary">' +
        esc(c.ordinary) +
        "</textarea></label>" +
        toggle("memory", "保留长期会话记忆", c.memory) +
        toggle("summary", "自动总结较早的消息", c.summary) +
        "</div>",
    );
  } else if (page === "contacts") {
    actions = btn("add", "添加会话", "plus", "primary");
    html = card(
      head("允许回复的对象", badge(c.contacts.length + " 个会话")) +
        '<p>仅回复名单内的会话。桌面直连请使用唯一的微信聊天标题，桥接模式填写实际 ID。</p><div class="forms full">' +
        field("search", "筛选会话", "", "search", "名称或 ID") +
        '</div><div id="list">' +
        (c.contacts.map(contactLine).join("") ||
          '<div class="empty">还没有会话，请先添加好友或群聊。</div>') +
        "</div>",
    );
  } else if (page === "ledger") {
    html = card(
      head("微信投递记录") +
        "<p>仅显示最近 20 次投递。结果不确定时不会自动重发，请先在手机上核实。</p>" +
        ledger(rows),
    );
  } else if (page === "logs") {
    html = card(
      head("消息服务日志") + '<p>最近 100 行，仅在这台设备上查看。</p><pre id="log">正在读取…</pre>',
    );
  } else if (page === "updates") {
    actions = btn("check", "检查更新", "refresh", "primary");
    html = card(
      '<div class="row"><img src="icon.svg" width="52" alt=""><div><h2>雾屿 · Mist Isle</h2><p>安装版本 v' +
        esc(version) +
        "　 Linux · Debian</p></div></div>" +
        line(
          u.ready
            ? "更新已下载，签名已验证"
            : u.available
              ? "发现新版本 " + u.version
              : u.checked
                ? "已是最新版本"
                : "尚未检查",
          u.message || "通过 GitHub Releases 获取稳定版本。",
          u.available
            ? btn(u.ready ? "install" : "download", u.ready ? "安装并重启" : "下载更新", "", "primary")
            : "",
        ) +
        line(
          "自动检查和下载",
          "控制台启动时和每 6 小时检查，安装前需要系统授权。",
          toggle("auto", "启用", c.auto),
        ) +
        line("项目主页", "luocuiyu / mist-isle", btn("repo", "打开 GitHub", "go")),
    );
  }
  $("actions").innerHTML = actions;
  $("view").innerHTML = html;
  if ($("mode")) {
    const sync = () => ($("bridge").hidden = $("mode").value !== "bridge");
    $("mode").onchange = sync;
    sync();
  }
  if ($("search"))
    $("search").oninput = () =>
      ($("list").innerHTML =
        c.contacts
          .map((r, i) =>
            (r.name + " " + r.id).toLowerCase().includes($("search").value.toLowerCase())
              ? contactLine(r, i)
              : "",
          )
          .join("") || '<div class="empty">未找到匹配会话</div>');
  if ($("auto")) $("auto").onchange = () => act("auto");
  if ($("log"))
    rpc("logs")
      .then((t) => {
        if ($("log")) $("log").textContent = t;
      })
      .catch((e) => toast(e.message));
}
function hint(saved) {
  return saved ? "已保存，留空保留" : "可选";
}
function ledger(rows) {
  const labels = {
    confirmed: "已回显",
    acknowledged: "已核实",
    uncertain: "待核对",
    pending: "等待发送",
    sending: "发送中",
  };
  return (
    rows
      .flatMap((r) =>
        r.steps.map((s, i) =>
          line(
            (r.chat_name || r.chat_id) + " · " + new Date(r.created_at * 1000).toLocaleString(),
            s.text || "[附件]",
            badge(labels[s.status] || s.status, s.status === "uncertain" ? "warn" : "good") +
              (page === "ledger" && s.status === "uncertain"
                ? flat("ack:" + r.id + ":" + i, "已收到") + flat("retry:" + r.id + ":" + i, "重发")
                : ""),
          ),
        ),
      )
      .join("") || '<div class="empty">暂无微信投递记录</div>'
  );
}
function confirmBox(title, fields, yes) {
  $("fields").innerHTML = "<h2>" + esc(title) + "</h2>" + fields;
  $("submit").textContent = yes;
  $("dialog").showModal();
  return new Promise((resolve) => {
    $("cancel").onclick = () => $("dialog").close("cancel");
    $("edit").onsubmit = (e) => {
      e.preventDefault();
      $("dialog").close("yes");
    };
    $("dialog").onclose = () => {
      resolve($("dialog").returnValue === "yes");
      $("dialog").returnValue = "";
    };
  });
}
const form = () =>
  page === "channels"
    ? values("wechat qq mode reader writer alias reader_key writer_key ws token webui_key boot")
    : values("base key clear_key model quiet persona ordinary memory summary");
async function refresh() {
  data = await rpc("status");
  draw();
}
async function openQQ() {
  if (!data) await refresh();
  page = "channels";
  draw();
  await act("qq-login");
}
async function scanQQ() {
  const params = values("webui_key");
  const status = await rpc("qq-login", params);
  if (status.logged) return toast("QQ 已登录，请检查 OneBot 连接");
  const dialog = $("dialog");
  const done = confirmBox(
    "使用手机 QQ 扫码",
    '<img id="qr" alt="QQ 登录二维码"><p id="scan">请在手机上确认登录。二维码仅在本机显示。</p>',
    "刷新二维码",
  );
  const qr = $("qr");
  qr.src = status.image;
  const expiry = setTimeout(() => {
    $("qr").removeAttribute("src");
    $("scan").textContent = "二维码已隐藏，请刷新后重新扫码。";
  }, 90000);
  let checking = false;
  const timer = setInterval(async () => {
    if (checking || !dialog.open) return;
    checking = true;
    try {
      const s = await rpc("qq-state", params);
      if (s.logged && dialog.open && $("qr") === qr) {
        dialog.close("logged");
        toast("QQ 已登录，请检查 OneBot 连接");
      }
    } catch (e) {
      if ($("scan")) $("scan").textContent = e.message;
      clearInterval(timer);
    } finally {
      checking = false;
    }
  }, 3500);
  const again = await done;
  clearInterval(timer);
  clearTimeout(expiry);
  $("fields").replaceChildren();
  if (again) await scanQQ();
}
async function act(command) {
  if (busy) return;
  const [op, arg, index] = command.split(":");
  if (Object.hasOwn(pages, op)) {
    page = op;
    draw();
    document.querySelector("main").scrollTop = 0;
    return;
  }
  busy = true;
  document.body.setAttribute("aria-busy", "true");
  try {
    let result,
      params = {};
    if (["edit", "add", "remove"].includes(op)) {
      const old = data.config.contacts[+arg] || {};
      if (op === "remove") {
        if (
          !(await confirmBox(
            "移除会话",
            "<p>停止回复 " + esc(old.name || old.id) + "，保留已有记录。</p>",
            "移除",
          ))
        )
          return;
      } else {
        if (
          !(await confirmBox(
            op === "add" ? "添加会话" : "编辑会话",
            select("network", "通道", old.channel, maps) +
              select("role", "回复规则", old.role, roles) +
              field("name", "名称 / 微信唯一备注", old.name) +
              field("peer", "微信 ID 或 QQ 号码", old.id, "text", "桌面直连微信可留空"),
            "保存",
          ))
        )
          return;
        params = values("network role name peer");
      }
      params.index = arg === undefined ? -1 : +arg;
    }
    if (op === "qq-login") return await scanQQ();
    if (
      op === "import-qq" &&
      !(await confirmBox(
        "导入本机网关",
        "<p>选择可信的 onebot11.json。将替换已保存的 QQ 地址和令牌，并读取同目录的 webui.json。未保存的表单内容会被丢弃。请先停止消息服务。</p>",
        "选择配置",
      ))
    )
      return;
    if (
      op === "local" &&
      !(await confirmBox(
        "本地安装包",
        "<p>只选择来自腾讯官网的 deb。雾屿能检查包名、架构和解包结果，无法确认文件来源。</p>",
        "选择安装包",
      ))
    )
      return;
    if (["launch", "fetch", "site", "local"].includes(op)) params.client = arg;
    if (op === "fetch") {
      if (
        !(await confirmBox(
          "下载 " + maps[arg] + " Linux",
          "<p>从腾讯官方下载适配当前架构的 .deb 文件，下载完成后打开系统安装器。请确认有足够的磁盘空间。</p>",
          "继续下载",
        ))
      )
        return;
      toast("正在下载客户端，请稍候…");
    }
    if (op === "save" || (op === "test" && page === "model")) params = form();
    if (op === "service") params.start = !data.health;
    if (
      op === "save" &&
      page === "channels" &&
      (params.wechat || params.qq) &&
      !(await confirmBox(
        "启用消息通道",
        "<p>启用后，运行中的服务会处理名单内的消息，并交给所选模型生成自动回复。请确认已获得相应授权。</p>",
        "保存",
      ))
    )
      return;
    if (op === "auto") params.auto = $("auto").checked;
    if (op === "retry" || op === "ack") {
      if (
        !(await confirmBox(
          "核实微信投递",
          "<p>" +
            (op === "retry" ? "已在手机确认未收到，仍要再次发送这条消息吗？" : "确定已收到这条消息吗？") +
            "</p>",
          "确认",
        ))
      )
        return;
      params = { row_id: arg, index: +index, confirm_not_received: op === "retry" };
    }
    if (
      op === "install" &&
      !(await confirmBox(
        "安装雾屿更新",
        "<p>系统将请求管理员授权。安装成功后会重新启动控制台和已运行的消息服务。</p>",
        "继续",
      ))
    )
      return;
    if (op !== "refresh") {
      if (["download", "test", "install", "check", "probe"].includes(op)) toast("正在处理，请稍候…");
      result = await rpc(op, params);
      if (result) toast(result);
    }
    if (!["test", "launch", "probe", "repo", "fetch", "site", "local"].includes(op)) await refresh();
  } catch (e) {
    toast(e.message);
  } finally {
    busy = false;
    document.body.removeAttribute("aria-busy");
  }
}
document.addEventListener("click", (e) => {
  const b = e.target.closest("[data-do]");
  if (b) act(b.dataset.do);
});
refresh().catch((e) => toast(e.message));
setInterval(() => {
  if (!busy && ["home", "updates"].includes(page) && !document.hidden) refresh().catch(() => {});
}, 6000);
