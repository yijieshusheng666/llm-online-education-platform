/* 基于LLM的在线教育辅助平台 · 前端交互
   仅实现需求文档明确要求的界面能力，不做文档之外的扩展。 */
(() => {
  const state = {
    token: getCookie("edu_token"),
    user: null,
    courses: [],
    courseId: null,
    conversationId: null,
    assignments: [],
    currentAssignment: null,
  };

  const VIEW_TITLES = {
    chat: "智能答疑", assignments: "作业", analytics: "学情分析",
    review: "批改复核", moderation: "内容审核", ops: "运营审计",
  };

  const SUBMISSION_STATUS = { DRAFT: "草稿", SUBMITTED: "已提交", LATE: "逾期提交", PRECHECKED: "已预批改", PUBLISHED: "已发布", GRADED: "已批改" };
  const ANSWER_MODE = {
    answer: "直接作答", guide: "引导模式", refuse: "拒答", handoff: "转人工",
    pending_review: "待审核", retrieval_only: "仅检索片段", chitchat: "闲聊", reviewed: "已审核",
  };
  const MOD_LAYER = { INPUT: "输入层", OUTPUT: "输出层" };
  const MOD_TARGET = { MESSAGE: "AI 回答", RESOURCE: "课程资源", INPUT: "用户提问" };
  const AUDIT_ACTION = {
    LOGIN: "登录", GUARDIAN_CONFIRM: "监护人确认", CHAT_BLOCKED: "答疑被拦截", SUBMISSION: "作业提交",
    PRECHECK: "AI 预批改", GRADING_REVIEW: "批改复核", GRADING_PUBLISH: "成绩发布", PRACTICE_SUBMIT: "练习作答",
    MASTERY_REFRESH: "掌握度刷新", REPORT_VIEW: "查看报告", CONVERSATION_ACCESS_DENIED: "会话越权访问",
    CONVERSATION_DELETE: "删除会话", MODERATION_REVIEW: "审核处置", RESOURCE_UPLOAD: "资源上传",
  };
  const AUDIT_RESULT = { OK: "成功", DENIED: "拒绝", FALLBACK: "降级" };
  const TARGET_TYPE = {
    USER: "用户", PERSONAL: "个人", COURSE: "课程", CLASS: "班级", ASSIGNMENT: "作业", SUBMISSION: "提交",
    GRADING: "批改", MESSAGE: "消息", RESOURCE: "资源", CONVERSATION: "会话", INPUT: "用户提问", INDEX: "知识库索引",
  };
  const QTYPE = { SINGLE: "单选", MULTI: "多选", JUDGE: "判断", FILL: "填空", SUBJECTIVE: "主观题" };

  /* ---------------- 基础 ---------------- */
  function getCookie(name) {
    const m = document.cookie.match(new RegExp("(^|;\\s*)" + name + "=([^;]*)"));
    return m ? decodeURIComponent(m[2]) : "";
  }
  function toast(msg, ms = 2400) {
    const el = document.getElementById("toast");
    el.textContent = msg;
    el.classList.add("show");
    clearTimeout(el._t);
    el._t = setTimeout(() => el.classList.remove("show"), ms);
  }
  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  }
  function fmtTime(iso, withSeconds) {
    if (!iso) return "—";
    const s = String(iso).replace("T", " ");
    return withSeconds ? s.slice(0, 19) : s.slice(0, 16);
  }
  function fmtInt(n) {
    const v = Number(n);
    return Number.isFinite(v) ? v.toLocaleString("zh-CN") : "—";
  }
  function fmtMoney(n) {
    const v = Number(n);
    return Number.isFinite(v) ? "¥" + v.toFixed(4) : "—";
  }
  function label(map, key, fallback) {
    return map[key] || fallback || key || "—";
  }
  function modeBadgeClass(mode) {
    if (mode === "guide") return "guide";
    if (mode === "handoff") return "handoff";
    if (mode === "refuse" || mode === "pending_review") return "refuse";
    if (mode === "retrieval_only") return "brand";
    return "";
  }
  function skeleton(rows = 3) {
    return `<div class="sk-card">${'<div class="skeleton sk-line w40"></div>'.repeat(1)}${
      '<div class="skeleton sk-line w80"></div>'.repeat(rows)}</div>`;
  }
  function emptyState(text, sub) {
    return `<div class="state">
      <div class="state-mark"><svg viewBox="0 0 24 24" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"><path d="M4 6h16M4 12h16M4 18h10"/></svg></div>
      <p>${esc(text)}</p>${sub ? `<p class="tiny">${esc(sub)}</p>` : ""}
    </div>`;
  }
  async function api(path, opts = {}) {
    const headers = Object.assign({}, opts.headers || {});
    if (state.token) headers["Authorization"] = "Bearer " + state.token;
    if (opts.body && !(opts.body instanceof FormData)) {
      headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(opts.body);
    }
    const res = await fetch(path, { ...opts, headers });
    let json = null;
    try { json = await res.json(); } catch (e) { /* 非 JSON */ }
    if (res.status === 401) { location.href = "/login"; throw new Error("未登录"); }
    if (!json) throw new Error("响应解析失败");
    if (json.code !== 0) {
      const err = new Error(json.message || "请求失败");
      err.payload = json;
      err.status = res.status;
      throw err;
    }
    return json.data;
  }

  /* ---------------- 启动 ---------------- */
  async function boot() {
    if (!state.token) { location.href = "/login"; return; }
    try {
      state.user = await api("/api/auth/me");
    } catch (e) { location.href = "/login"; return; }

    const account = state.user.account || "U";
    const initial = account.slice(0, 1).toUpperCase();
    document.getElementById("userName").textContent = account;
    document.getElementById("userRole").textContent = state.user.role_label || "—";
    document.getElementById("userAvatar").textContent = initial;
    document.getElementById("topAvatar").textContent = initial;

    applyRoleVisibility();
    updateChatAccess();
    await loadCourses();
    bindEvents();
    switchView(defaultView());
    document.getElementById("app").inert = false;
  }

  function defaultView() {
    const r = state.user.role;
    if (r === "STUDENT") return "chat";
    if (r === "TEACHER" || r === "ASSISTANT") return "review";
    if (r === "COURSE_ADMIN") return "assignments";
    if (r === "MODERATOR") return "moderation";
    if (r === "ADMIN") return "ops";
    return "chat";
  }

  function applyRoleVisibility() {
    const r = state.user.role;
    const allow = {
      chat: ["STUDENT", "TEACHER", "ASSISTANT"],
      assignments: ["STUDENT", "TEACHER", "ASSISTANT", "COURSE_ADMIN"],
      analytics: ["STUDENT", "TEACHER", "ASSISTANT", "COURSE_ADMIN"],
      review: ["TEACHER", "ASSISTANT"],
      moderation: ["MODERATOR", "ADMIN", "COURSE_ADMIN"],
      ops: ["ADMIN"],
    };
    document.querySelectorAll(".tab").forEach((t) => {
      const v = t.dataset.view;
      t.hidden = !(allow[v] || []).includes(r);
    });
    document.getElementById("conversationSection").hidden = !allow.chat.includes(r);
    document.getElementById("analyticsTabs").hidden = r !== "STUDENT";
    if (r !== "STUDENT") {
      document.querySelector("#view-analytics h1").textContent = "班级学情";
      document.querySelector("#view-analytics .hint").textContent = "选择班级查看当日快照，包括掌握度分布、作业进度和常见错题。";
    }
  }

  function updateChatAccess() {
    const pending = state.user.role === "STUDENT" && !state.user.guardian_confirmed;
    document.getElementById("guardianNotice").hidden = !pending;
    document.getElementById("chatForm").hidden = pending || state.user.role === "COURSE_ADMIN";
    document.querySelector(".suggests").hidden = document.getElementById("chatForm").hidden;
  }

  async function loadCourses() {
    try {
      state.courses = await api("/api/courses");
    } catch (e) { state.courses = []; }
    const sel = document.getElementById("courseSelect");
    sel.innerHTML = "";
    if (!state.courses.length) {
      sel.innerHTML = '<option value="">（无可见课程）</option>';
      return;
    }
    state.courses.forEach((c) => {
      const o = document.createElement("option");
      o.value = c.id;
      o.textContent = c.name + "（" + c.status + "）";
      sel.appendChild(o);
    });
    state.courseId = Number(state.courses[0].id);
    await refreshKbStatus();
    await loadConversations();
  }

  async function refreshKbStatus() {
    if (!state.courseId) return;
    const el = document.getElementById("kbStatus");
    el.className = "kb-status";
    try {
      const s = await api("/api/kb/" + state.courseId + "/status");
      if (s.status === "READY") {
        el.textContent = "已就绪 · " + s.chunk_count + " 片段 · v" + s.index_version;
        el.classList.add("ready");
      } else if (s.status === "NOT_BUILT") {
        el.textContent = "未构建（AI 答疑不可用）";
        el.classList.add("warn");
      } else {
        el.textContent = "构建中 / 失败：" + s.status;
        el.classList.add("warn");
      }
    } catch (e) {
      el.textContent = "状态获取失败";
    }
  }

  /* ---------------- 视图切换 ---------------- */
  function switchView(view) {
    document.querySelectorAll(".tab").forEach((t) =>
      t.classList.toggle("active", t.dataset.view === view));
    document.querySelectorAll(".view").forEach((v) =>
      v.hidden = v.id !== "view-" + view);
    document.getElementById("topbarTitle").textContent = VIEW_TITLES[view] || "";
    closeDrawer();
    if (view === "assignments") loadAssignments();
    if (view === "review") loadReviewList();
    if (view === "moderation") loadModeration();
    if (view === "ops") loadOps("usage");
    if (view === "analytics") {
      if (state.user.role === "STUDENT") loadAnalytics("mastery");
      else loadClassReport();
    }
  }

  function setSeg(containerId, kind) {
    document.querySelectorAll("#" + containerId + " .seg").forEach((b) =>
      b.classList.toggle("active", b.dataset.kind === kind));
  }

  /* ---------------- 移动端抽屉 ---------------- */
  function openDrawer() {
    document.getElementById("sidebar").classList.add("open");
    document.getElementById("scrim").hidden = false;
    document.getElementById("btnMenu").setAttribute("aria-expanded", "true");
  }
  function closeDrawer() {
    document.getElementById("sidebar").classList.remove("open");
    document.getElementById("scrim").hidden = true;
    document.getElementById("btnMenu").setAttribute("aria-expanded", "false");
  }

  /* ---------------- 答疑 ---------------- */
  async function loadConversations() {
    if (document.getElementById("conversationSection").hidden) return;
    const box = document.getElementById("convList");
    box.innerHTML = "";
    try {
      const data = await api("/api/conversations?course_id=" + state.courseId);
      if (!data.list.length) {
        box.innerHTML = '<div class="conv-empty">暂无会话</div>';
        return;
      }
      data.list.forEach((c) => {
        const b = document.createElement("button");
        b.className = "conv-item" + (c.id === state.conversationId ? " active" : "");
        const s = document.createElement("span");
        s.textContent = c.title || ("会话 #" + c.id);
        b.appendChild(s);
        b.onclick = () => openConversation(c.id);
        box.appendChild(b);
      });
    } catch (e) { /* 忽略 */ }
  }

  async function openConversation(id) {
    state.conversationId = id;
    switchView("chat");
    const scroll = document.getElementById("chatScroll");
    scroll.innerHTML = "";
    document.getElementById("chatEmpty").hidden = true;
    try {
      const conv = await api("/api/conversations/" + id);
      conv.messages.forEach((m) => renderMessage(m.role, m.content, m));
      scroll.scrollTop = scroll.scrollHeight;
      await loadConversations();
    } catch (e) { toast(e.message); }
  }

  function resetChat() {
    state.conversationId = null;
    document.getElementById("chatScroll").innerHTML = "";
    document.getElementById("chatEmpty").hidden = false;
    document.getElementById("citationPanel").hidden = true;
    document.getElementById("questionInput").focus();
  }

  function renderMessage(role, content, meta = {}, opts = {}) {
    const scroll = document.getElementById("chatScroll");
    document.getElementById("chatEmpty").hidden = true;
    if (!scroll.querySelector(".msg")) scroll.innerHTML = "";

    const wrap = document.createElement("div");
    wrap.className = "msg " + (role === "user" ? "user" : "assistant");
    wrap._citations = meta.citations || [];

    const av = document.createElement("div");
    av.className = "avatar";
    av.textContent = role === "user" ? "我" : "AI";

    const body = document.createElement("div");
    body.className = "msg-body";

    const bubble = document.createElement("div");
    bubble.className = "bubble";
    bubble.innerHTML = renderTextWithCitations(content, meta.citations || []);
    body.appendChild(bubble);

    if (role === "assistant" && !opts.deferMeta) {
      body.appendChild(buildMeta(meta));
    }

    wrap.appendChild(av);
    wrap.appendChild(body);
    scroll.appendChild(wrap);
    scroll.scrollTop = scroll.scrollHeight;
    return { wrap, bubble, body };
  }

  function buildMeta(meta) {
    const m = document.createElement("div");
    m.className = "msg-meta";

    const mode = meta.answer_mode || meta.mode;
    if (mode) {
      const b = document.createElement("span");
      b.className = "badge " + modeBadgeClass(mode);
      b.textContent = label(ANSWER_MODE, mode, mode);
      m.appendChild(b);
    }
    const lab = document.createElement("span");
    lab.textContent = meta.label || "由 AI 生成，请核对引用";
    m.appendChild(lab);

    if (meta.first_token_ms != null) {
      const t = document.createElement("span");
      t.textContent = "首字 " + meta.first_token_ms + "ms";
      m.appendChild(t);
    }
    if (meta.incomplete) {
      const w = document.createElement("span");
      w.className = "badge refuse";
      w.textContent = "不完整";
      m.appendChild(w);
    }
    if (meta.id || meta.message_id) {
      const mid = meta.id || meta.message_id;
      const fb = document.createElement("span");
      fb.className = "fb";
      fb.innerHTML =
        '<button class="ghost mini" data-fb="UP" data-mid="' + esc(mid) + '">有用</button>' +
        '<button class="ghost mini" data-fb="DOWN" data-mid="' + esc(mid) + '">没用</button>';
      m.appendChild(fb);
    }
    return m;
  }

  function renderTextWithCitations(text, citations) {
    const byMarker = {};
    citations.forEach((c) => { byMarker[c.marker] = c; });
    let html = esc(text);
    html = html.replace(/\[(\d{1,2})\]/g, (all, n) => {
      const c = byMarker[Number(n)];
      const cls = c && c.valid === false ? "cite-ref invalid" : "cite-ref";
      const tip = c ? `来源：${c.resource_title || "资源"} 第 ${c.page_no} 页` : "引用无效";
      return '<button class="' + cls + '" data-marker="' + n + '" title="' + esc(tip) + '">' + n + "</button>";
    });
    return html;
  }

  function showCitations(marker, citations) {
    const panel = document.getElementById("citationPanel");
    const body = document.getElementById("cpBody");
    const list = (citations || []).filter((c) => String(c.marker) === String(marker));
    if (!list.length) { panel.hidden = true; return; }
    body.innerHTML = list.map((c) => `
      <div class="cite-card${c.valid === false ? " invalid" : ""}">
        <div class="cc-src"><span class="cc-idx">${esc(c.marker)}</span>${esc(c.resource_title || "资源")} · 第 ${esc(c.page_no)} 页${c.section_path ? " · " + esc(c.section_path) : ""}${c.valid === false ? ' · <span class="badge refuse">引用无效</span>' : ""}</div>
        <div class="cc-body">${esc(c.excerpt || "")}</div>
      </div>`).join("");
    panel.hidden = false;
    body.scrollTop = 0;
  }

  let lastCitations = [];

  async function sendQuestion(e) {
    e.preventDefault();
    const input = document.getElementById("questionInput");
    const q = input.value.trim();
    if (!q) return;
    if (!state.courseId) { toast("请先选择课程"); return; }

    const btn = document.getElementById("btnSend");
    if (btn.disabled || document.getElementById("chatForm").hidden) return;
    btn.disabled = true;
    input.value = "";
    input.style.height = "";
    document.getElementById("charCount").textContent = "0 / 1000";

    renderMessage("user", q);
    const holder = renderMessage("assistant", "", {}, { deferMeta: true });
    const bubble = holder.bubble;
    bubble.classList.add("streaming");
    bubble.textContent = "";

    lastCitations = [];
    holder.wrap._citations = lastCitations;
    let acc = "";
    const fd = new FormData();
    fd.append("course_id", state.courseId);
    fd.append("question", q);
    if (state.conversationId) fd.append("conversation_id", state.conversationId);

    try {
      const res = await fetch("/api/chat/stream", {
        method: "POST",
        headers: { Authorization: "Bearer " + state.token },
        body: fd,
      });

      if (!res.ok && res.status !== 200) {
        const j = await res.json().catch(() => null);
        bubble.textContent = (j && (j.message || (j.detail && j.detail.message))) || "请求失败";
        return;
      }
      const ctype = res.headers.get("content-type") || "";
      if (ctype.includes("application/json")) {
        const j = await res.json();
        bubble.textContent = (j.data && j.data.notice) || j.message || "知识库构建中";
        return;
      }

      const reader = res.body.getReader();
      const decoder = new TextDecoder("utf-8");
      let buf = "";
      const scroll = document.getElementById("chatScroll");

      for (;;) {
        const { value, done: finished } = await reader.read();
        if (finished) break;
        buf += decoder.decode(value, { stream: true });
        const parts = buf.split("\n\n");
        buf = parts.pop();
        for (const part of parts) {
          const ev = [];
          let data = "";
          part.split("\n").forEach((line) => {
            if (line.startsWith("event:")) ev.push(line.slice(6).trim());
            else if (line.startsWith("data:")) data += line.slice(5).trim();
          });
          if (!data) continue;
          let obj;
          try { obj = JSON.parse(data); } catch (err) { continue; }
          const name = ev[0] || "delta";

          if (name === "meta" && obj.conversation_id) {
            state.conversationId = obj.conversation_id;
          } else if (name === "delta") {
            acc += obj.text || "";
            bubble.innerHTML = renderTextWithCitations(acc, lastCitations);
            scroll.scrollTop = scroll.scrollHeight;
          } else if (name === "citation") {
            lastCitations.push(obj);
          } else if (name === "error") {
            acc += (acc ? "\n\n" : "") + (obj.message || "生成失败");
            bubble.innerHTML = renderTextWithCitations(acc, lastCitations);
            if (obj.degraded) toast("生成服务降级：仅返回检索片段");
          } else if (name === "done") {
            bubble.innerHTML = renderTextWithCitations(acc, lastCitations);
            holder.body.appendChild(buildMeta(obj));
          }
        }
      }
      await loadConversations();
    } catch (err) {
      bubble.textContent = "网络异常：" + err.message;
    } finally {
      bubble.classList.remove("streaming");
      btn.disabled = false;
      input.focus();
    }
  }

  /* ---------------- 作业 ---------------- */
  async function loadAssignments() {
    const box = document.getElementById("assignmentList");
    box.innerHTML = skeleton(2);
    try {
      const data = state.courseId ? await api("/api/assignments?course_id=" + state.courseId + "&size=50") : { list: [] };
      state.assignments = data.list;
      if (!data.list.length) {
        box.innerHTML = emptyState("暂无作业", "教师发布作业后会显示在这里。");
        return;
      }
      box.innerHTML = "";
      data.list.forEach((a) => {
        const b = document.createElement("button");
        b.className = "item";
        const sub = a.my_submission;
        b.innerHTML = `<div class="item-title">${esc(a.title)}</div>
          <div class="item-sub">
            <span class="badge${a.type === "EXAM" ? " guide" : ""}">${esc(a.type_label)}</span>
            <span>满分 ${esc(a.total_score)}</span>
            <span>${a.due_at ? "截止 " + esc(fmtTime(a.due_at)) : "无截止"}</span>
            ${sub ? `<span class="badge ok">${esc(label(SUBMISSION_STATUS, sub.status, sub.status))}</span>` : ""}
          </div>`;
        b.onclick = () => openAssignment(a);
        box.appendChild(b);
      });
    } catch (e) {
      box.innerHTML = emptyState(e.message);
    }
  }

  function readAnswers(content) {
    try {
      const data = JSON.parse(content);
      if (data && data.objective && typeof data.objective === "object") {
        return { text: data.text || "", objective: data.objective };
      }
    } catch { /* 普通文本直接回填 */ }
    return { text: content || "", objective: {} };
  }

  function questionFields(q, saved, editable) {
    const name = "q-" + q.id;
    const answer = String(saved[q.id] || "");
    const options = q.qtype === "JUDGE" ? ["正确", "错误"] : q.options;
    const disabled = editable ? "" : " disabled";
    if (q.qtype === "SUBJECTIVE") return "";
    if (q.qtype === "FILL" || !options?.length) {
      return `<input class="control" data-qid="${q.id}" aria-label="第 ${q.seq} 题答案" placeholder="输入答案" value="${esc(answer)}"${disabled}>`;
    }
    const type = q.qtype === "MULTI" ? "checkbox" : "radio";
    return `<div class="q-options" role="group" aria-label="第 ${q.seq} 题选项">${options.map((option, i) => {
      const key = q.qtype === "JUDGE" ? ["T", "F"][i] : String.fromCharCode(65 + i);
      return `<label><input type="${type}" data-qid="${q.id}" name="${name}" value="${key}"${answer.includes(key) ? " checked" : ""}${disabled}>${key}. ${esc(option)}</label>`;
    }).join("")}</div>`;
  }

  function bindDownload(container, sub) {
    const button = container.querySelector("[data-download]");
    if (!button) return;
    button.onclick = async () => {
      try {
        const res = await fetch(sub.file_path, { headers: { Authorization: "Bearer " + state.token } });
        if (!res.ok) throw new Error("附件下载失败");
        const url = URL.createObjectURL(await res.blob());
        const link = document.createElement("a");
        link.href = url;
        link.download = sub.file_name || "作答附件";
        link.click();
        setTimeout(() => URL.revokeObjectURL(url), 30000);
      } catch (e) { toast(e.message); }
    };
  }

  async function openAssignment(a) {
    state.currentAssignment = a;
    document.querySelectorAll("#assignmentList .item").forEach((el, i) =>
      el.classList.toggle("active", state.assignments[i] && state.assignments[i].id === a.id));

    const detailBox = document.getElementById("assignmentDetail");
    detailBox.innerHTML = skeleton(3);
    let detail;
    try {
      detail = await api("/api/assignments/" + a.id);
    } catch (e) { detailBox.innerHTML = emptyState(e.message); return; }

    const isStudent = state.user.role === "STUDENT";
    const sub = a.my_submission;
    let submission;
    try {
      if (sub) submission = await api("/api/submissions/" + sub.id);
    } catch (e) { detailBox.innerHTML = emptyState(e.message); return; }
    if (state.currentAssignment !== a) return;
    const saved = readAnswers(submission?.content);
    const canSubmit = isStudent && submission?.status !== "PUBLISHED";
    const acceptsText = detail.submit_mode !== "FILE";
    const acceptsFile = ["FILE", "BOTH"].includes(detail.submit_mode);

    let html = `<div class="card-head">
        <div>
          <h2 style="margin:0">${esc(detail.title)}</h2>
          <p class="muted" style="margin:4px 0 0">${esc(detail.type_label)} · 满分 ${esc(detail.total_score)} · 提交方式 ${esc(detail.submit_mode)}${detail.due_at ? " · 截止 " + esc(fmtTime(detail.due_at)) : ""}</p>
        </div>
      </div>
      <div class="card">
        <h3>AI 作答策略</h3>
        <p style="margin:0">${esc(detail.ai_policy)}</p>
        ${detail.ai_locked ? '<div class="ai-label warn" style="margin:12px 0 0">考试类作业：AI 作答入口已关闭，仅保留材料检索</div>' : ""}
      </div>`;

    const rubric = detail.subjective_rubric || detail.rubric || [];
    if (rubric.length) {
      html += `<h3>主观题评分标准</h3>
        <div class="table-wrap"><table><thead><tr><th>维度</th><th class="num">分值</th><th>得分要点</th><th>常见扣分</th></tr></thead><tbody>
        ${rubric.map((r) => `<tr><td>${esc(r.dimension)}</td><td class="num">${esc(r.score)}</td><td>${esc(r.points)}</td><td>${esc(r.deduction || "—")}</td></tr>`).join("")}
        </tbody></table></div>`;
    }

    if (detail.questions && detail.questions.length) {
      html += `<h3>题目（${detail.questions.length}）</h3><ol class="qlist">` + detail.questions.map((q) =>
        `<li><div class="q-stem">${esc(q.stem)}</div>
          <div class="q-meta"><span class="badge">${esc(label(QTYPE, q.qtype, q.qtype))}</span><span class="tiny">${esc(q.score)} 分</span><span class="tiny">难度 ${esc(q.difficulty)}</span></div>
          ${questionFields(q, saved.objective, canSubmit && acceptsText)}</li>`).join("") + "</ol>";
    }

    if (isStudent) {
      if (sub) {
        html += `<h3>我的提交</h3>
          <p class="muted">状态：<span class="badge">${esc(label(SUBMISSION_STATUS, sub.status, sub.status))}</span>${sub.is_draft ? " 草稿" : ""}${sub.late ? " · 逾期提交" : ""} · ${sub.submitted_at ? esc(fmtTime(sub.submitted_at, true)) : "未提交"}</p>`;
        {
          if (submission.file_path) html += '<button class="ghost mini" data-download>下载已保存的附件</button>';
          const g = submission.grading;
          if (g && !g.pending_review) {
            html += `<div class="card">
              <div class="ai-label warn">AI 预批改，以教师复核为准</div>
              <div class="kpis" style="margin:12px 0">
                <div class="kpi metric accent"><span class="v">${g.total_score ?? "—"}<span style="font-size:14px;font-weight:500;color:var(--muted)"> / ${esc(detail.total_score)}</span></span><span class="k">总分</span></div>
                <div class="kpi metric"><span class="v">${g.published ? "已发布" : "待确认"}</span><span class="k">成绩状态</span></div>
              </div>
              ${(g.items || []).length ? `<div class="table-wrap"><table><thead><tr><th>维度</th><th class="num">得分</th><th class="num">满分</th><th>判定理由</th></tr></thead><tbody>
                ${g.items.map((it) => `<tr><td>${esc(it.dimension)}</td><td class="num">${esc(it.score)}</td><td class="num">${esc(it.max_score)}</td><td class="tiny">${esc(it.reason || "")}</td></tr>`).join("")}
              </tbody></table></div>` : ""}
              ${g.comment ? `<h3>评语</h3><p style="margin:0">${esc(g.comment)}</p>` : ""}
            </div>`;
          } else if (g && g.pending_review) {
            html += `<p class="tiny">${esc(g.notice || "")}</p>`;
          }
        }
      }
      if (canSubmit) {
        html += `<h3>提交作答</h3>
          ${acceptsText ? `<textarea id="subContent" class="control" aria-label="文字作答" rows="5" placeholder="输入文字作答或解题思路">${esc(saved.text)}</textarea>` : ""}
          ${acceptsFile ? `<label class="sub-file">作答附件${submission?.file_path ? "（重新选择将替换已保存的文件）" : acceptsText ? "（选填）" : "（提交时必填）"}
            <input type="file" id="subFile"></label>` : ""}
          <div class="sub-actions">
            <span class="tiny" id="subCount" aria-live="polite"></span>
            ${!sub || sub.is_draft ? '<button class="ghost" id="btnDraft">保存草稿</button>' : ""}
            <button class="primary" id="btnSubmit">${sub && !sub.is_draft ? "重新提交" : "提交"}</button>
          </div>`;
      } else if (saved.text) {
        html += `<h3>文字作答</h3><div class="answer-box">${esc(saved.text)}</div>`;
      }
    } else if (state.user.role !== "COURSE_ADMIN") {
      html += `<p class="tiny">教师视图：请到「批改复核」页处理提交。</p>`;
    }

    detailBox.innerHTML = html;
    detailBox.scrollTop = 0;

    bindDownload(detailBox, submission);
    if (!canSubmit) return;
    const ta = detailBox.querySelector("#subContent");
    const count = detailBox.querySelector("#subCount");
    const fields = [...detailBox.querySelectorAll("[data-qid]")];
    const questions = new Set(fields.map((el) => el.dataset.qid));
    const collect = () => {
      const objective = {};
      for (const field of fields) {
        if (field.type !== "text" && !field.checked) continue;
        const id = field.dataset.qid;
        if (field.value.trim()) objective[id] = (objective[id] || "") + field.value.trim();
      }
      return objective;
    };
    const update = () => {
      const parts = [];
      if (questions.size && acceptsText) parts.push(`已答 ${Object.keys(collect()).length} / ${questions.size} 题`);
      if (ta) parts.push(ta.value.length + " 字");
      count.textContent = parts.join(" · ");
    };
    fields.forEach((el) => el.addEventListener("input", update));
    ta?.addEventListener("input", update);
    update();

    async function submitWork(draft) {
      const text = ta?.value || "";
      const objective = collect();
      const file = detailBox.querySelector("#subFile")?.files[0];
      if (!draft && !file && !submission?.file_path && !text.trim() && !Object.keys(objective).length) {
        toast(acceptsText ? "请先作答" : "请上传作答附件");
        return;
      }
      const fd = new FormData();
      fd.append("is_draft", String(draft));
      if (acceptsText) fd.append("content", questions.size ? JSON.stringify({ text, objective }) : text);
      if (file) fd.append("file", file);
      const actions = detailBox.querySelectorAll(".sub-actions button");
      actions.forEach((b) => b.disabled = true);
      try {
        const result = await api("/api/assignments/" + a.id + "/submissions", {
          method: "POST", headers: { "Idempotency-Key": "sub-" + a.id + "-" + Date.now() }, body: fd,
        });
        toast(result.message || "已保存");
        await loadAssignments();
        const fresh = state.assignments.find((item) => item.id === a.id);
        if (fresh && state.currentAssignment === a) await openAssignment(fresh);
      } catch (e) { toast(e.message); }
      finally { actions.forEach((b) => b.disabled = false); }
    }
    detailBox.querySelector("#btnDraft")?.addEventListener("click", () => submitWork(true));
    detailBox.querySelector("#btnSubmit").onclick = () => submitWork(false);
  }

  /* ---------------- 学情 ---------------- */
  let reportRequest = 0;
  async function loadClassReport(classId) {
    const request = ++reportRequest;
    const courseId = state.courseId;
    const body = document.getElementById("analyticsBody");
    const select = document.getElementById("classSelect");
    const filter = document.getElementById("classFilter");
    const date = document.getElementById("snapshotDate");
    body.innerHTML = skeleton(3);
    date.textContent = "";
    try {
      if (!classId) {
        filter.hidden = true;
        const classes = courseId ? await api("/api/analytics/classes?course_id=" + courseId) : [];
        if (request !== reportRequest) return;
        if (!classes.length) { body.innerHTML = emptyState("当前课程暂无可查看的班级"); return; }
        select.replaceChildren(...classes.map((c) => new Option(c.name, c.id)));
        filter.hidden = false;
        classId = select.value;
      }
      const data = await api("/api/analytics/report?scope_type=CLASS&scope_id=" + classId + "&course_id=" + courseId);
      if (request !== reportRequest) return;
      const report = data.content;
      const distribution = Object.entries(report.mastery_distribution);
      const assessed = distribution.reduce((n, [, count]) => n + count, 0);
      date.textContent = data.stat_date + " 快照 · 计算版本 " + data.calc_version;
      const metrics = [
        ["班级人数", report.student_count], ["已评估人数", assessed],
        ["平均掌握度", report.mastery_average ?? "—"],
        ["已交 / 应交份数", report.assignment.submitted + " / " + report.assignment.total],
      ];
      body.innerHTML = `
        <div class="kpis">${metrics.map(([name, value]) =>
          `<div class="kpi metric"><span class="k">${esc(name)}</span><span class="v">${esc(value)}</span></div>`
        ).join("")}</div>
        <div class="grid2">
          <section class="card"><h3>掌握度分布</h3>
            ${assessed ? distribution.map(([band, count]) => `<div class="bar-row">
              <div><div class="bar-label">${esc(band)} 分</div>
                <div class="bar"><i style="width:${100 * count / assessed}%"></i></div></div>
              <div class="bar-val">${count} 人</div></div>`).join("") : '<p class="muted">暂无可评估的作答记录。</p>'}
          </section>
          <section class="card"><h3>常见错题</h3>
            ${report.common_mistakes.length ? `<div class="table-wrap"><table>
              <thead><tr><th>知识点</th><th class="num">错题数</th><th class="num">涉及人数</th></tr></thead>
              <tbody>${report.common_mistakes.map((m) => `<tr><td>${esc(m.name || "未关联知识点")}</td>
                <td class="num">${m.count}</td><td class="num">${m.students}</td></tr>`).join("")}</tbody>
            </table></div>` : '<p class="muted">班级暂无错题记录。</p>'}
          </section>
        </div>
        <section class="card"><h3>近期作业进度</h3>
          ${report.progress_gap.length ? `<div class="table-wrap"><table>
            <thead><tr><th>作业</th><th class="num">已交</th><th class="num">应交</th><th class="num">未交</th></tr></thead>
            <tbody>${report.progress_gap.map((a) => `<tr><td>${esc(a.title)}</td>
              <td class="num">${a.submitted}</td><td class="num">${a.students}</td><td class="num">${a.gap}</td></tr>`).join("")}</tbody>
          </table></div>` : '<p class="muted">当前课程暂无作业。</p>'}
        </section>`;
    } catch (e) {
      if (request === reportRequest) body.innerHTML = emptyState(e.message);
    }
  }

  async function loadAnalytics(kind) {
    const request = ++reportRequest;
    setSeg("analyticsTabs", kind);
    const body = document.getElementById("analyticsBody");
    body.innerHTML = skeleton(3);
    try {
      if (kind === "mastery") {
        const d = await api("/api/analytics/mastery" + (state.courseId ? "?course_id=" + state.courseId : ""));
        if (request !== reportRequest) return;
        if (!d.items.length) {
          body.innerHTML = `<div class="card">${emptyState("暂无掌握度数据", "完成练习或作业客观题后生成。计算版本：" + d.calc_version)}</div>`;
          return;
        }
        const level = (s) => (s < 60 ? "low" : (s < 80 ? "mid" : ""));
        body.innerHTML = `
          <div class="kpis">
            <div class="kpi metric accent"><span class="v">${esc(d.overall)}</span><span class="k">综合掌握度 / 100</span><span class="d">计算版本 ${esc(d.calc_version)}</span></div>
            <div class="kpi metric"><span class="v">${d.items.length}</span><span class="k">已评估知识点</span></div>
            <div class="kpi metric"><span class="v">${d.by_chapter.length}</span><span class="k">覆盖章节</span></div>
            <div class="kpi metric"><span class="v">${d.items.filter((i) => i.score < 60).length}</span><span class="k">薄弱知识点（<60）</span></div>
          </div>
          <div class="card"><h3>章节掌握度</h3>
            ${d.by_chapter.map((c) => `<div class="bar-row">
              <div><div class="bar-label">${esc(c.chapter)}</div><div class="bar ${level(c.score)}"><i style="width:${c.score}%"></i></div></div>
              <div class="bar-val">${esc(c.score)}</div>
            </div>`).join("")}
          </div>
          <div class="card"><h3>知识点明细</h3>
            <div class="table-wrap"><table><thead><tr><th>知识点</th><th>章节</th><th style="width:180px">掌握度</th><th class="num">分值</th></tr></thead><tbody>
            ${d.items.map((i) => `<tr><td>${esc(i.name)}</td><td class="muted">${esc(i.chapter)}</td>
              <td><div class="bar ${level(i.score)}" style="margin:0"><i style="width:${i.score}%"></i></div></td>
              <td class="num">${esc(i.score)}</td></tr>`).join("")}
            </tbody></table></div>
          </div>
          ${d.drilldown_attempts && d.drilldown_attempts.length ? `<div class="card"><h3>原始作答记录（下钻）</h3>
            <div class="table-wrap"><table><thead><tr><th>题目</th><th>知识点</th><th class="num">难度</th><th>结果</th><th>时间</th></tr></thead><tbody>
            ${d.drilldown_attempts.slice(0, 30).map((a) => `<tr><td>${esc((a.stem || "").slice(0, 44))}</td><td class="muted">${esc(a.knowledge_point || "—")}</td>
              <td class="num">${esc(a.difficulty)}</td>
              <td>${a.is_correct ? '<span class="badge ok">正确</span>' : '<span class="badge refuse">错误</span>'}</td>
              <td class="tiny">${esc(fmtTime(a.attempted_at, true))}</td></tr>`).join("")}
            </tbody></table></div></div>` : ""}`;
      } else if (kind === "report") {
        const d = await api("/api/analytics/report?scope_type=PERSONAL" + (state.courseId ? "&course_id=" + state.courseId : ""));
        if (request !== reportRequest) return;
        const c = d.content;
        body.innerHTML = `<div class="card">
          <div class="ai-label">报告快照 · ${esc(d.stat_date)} · 计算版本 ${esc(d.calc_version || "")}</div>
          <div class="kpis">
            <div class="kpi metric accent"><span class="v">${c.mastery_overall ?? "—"}</span><span class="k">综合掌握度</span></div>
            <div class="kpi metric"><span class="v">${esc(c.assignment.completion_rate)}%</span><span class="k">作业完成率（${esc(c.assignment.completed)}/${esc(c.assignment.total)}）</span></div>
            <div class="kpi metric"><span class="v">${esc(c.practice.accuracy)}%</span><span class="k">练习正确率（${esc(c.practice.attempts)} 次）</span></div>
            <div class="kpi metric"><span class="v">${Math.round(c.study_seconds / 60)}</span><span class="k">学习时长（分钟）</span></div>
          </div>
          <h3>薄弱知识点</h3>
          ${c.weak_points.length ? `<div class="table-wrap"><table><thead><tr><th>知识点</th><th>章节</th><th class="num">掌握度</th></tr></thead><tbody>
            ${c.weak_points.map((w) => `<tr><td>${esc(w.name)}</td><td class="muted">${esc(w.chapter)}</td><td class="num">${esc(w.score)}</td></tr>`).join("")}
          </tbody></table></div>` : '<p class="muted">暂无</p>'}
          <p class="tiny" style="margin-top:12px">快照一经生成不再变更，后续数据变化体现为新的快照。</p></div>`;
      } else if (kind === "mistakes") {
        const list = await api("/api/analytics/mistakes" + (state.courseId ? "?course_id=" + state.courseId : ""));
        if (request !== reportRequest) return;
        if (!list.length) { body.innerHTML = `<div class="card">${emptyState("错题本为空", "连续两次答对后自动移出错题本。")}</div>`; return; }
        body.innerHTML = `<div class="card"><h3>错题本（${list.length}）</h3>
          <div class="table-wrap"><table><thead><tr><th>题目</th><th>知识点</th><th>我的作答</th><th>正确答案</th><th class="num">连续答对</th><th></th></tr></thead><tbody>
          ${list.map((m) => `<tr><td>${esc((m.stem || "").slice(0, 44))}</td><td class="muted">${esc(m.knowledge_point || "—")}</td>
            <td>${esc(m.wrong_answer || "—")}</td><td>${esc(m.correct_answer || "—")}</td>
            <td class="num">${esc(m.consecutive_correct ?? 0)}</td>
            <td class="actions"><button class="ghost mini" data-redo="${m.id}">重做</button></td></tr>`).join("")}
          </tbody></table></div>
          <p class="tiny" style="margin-top:12px">连续两次答对后自动移出错题本。</p></div>`;
        body.querySelectorAll("[data-redo]").forEach((btn) => {
          btn.onclick = () => startRedo(btn);
        });
      }
    } catch (e) {
      body.innerHTML = `<div class="card">${emptyState(e.message)}</div>`;
    }
  }

  function startRedo(btn) {
    const cell = btn.parentElement;
    cell.innerHTML = `<span style="display:inline-flex;gap:6px;align-items:center">
      <input class="control" style="width:140px;padding:4px 8px" placeholder="输入答案">
      <button class="primary sm" data-ok>确定</button>
      <button class="ghost mini" data-cancel>取消</button></span>`;
    const input = cell.querySelector("input");
    input.focus();
    const restore = () => { cell.innerHTML = '<button class="ghost mini" data-redo="' + btn.dataset.redo + '">重做</button>';
      cell.querySelector("[data-redo]").onclick = () => startRedo(cell.querySelector("[data-redo]")); };
    cell.querySelector("[data-cancel]").onclick = restore;
    const submit = async () => {
      const answer = input.value.trim();
      if (!answer) { toast("请输入答案"); return; }
      try {
        const r = await api("/api/mistakes/" + btn.dataset.redo + "/redo", { method: "POST", body: { answer } });
        toast(r.message);
        loadAnalytics("mistakes");
      } catch (e) { toast(e.message); }
    };
    cell.querySelector("[data-ok]").onclick = submit;
    input.onkeydown = (e) => { if (e.key === "Enter") { e.preventDefault(); submit(); } };
  }

  /* ---------------- 复核 ---------------- */
  async function loadReviewList() {
    const box = document.getElementById("reviewList");
    box.innerHTML = skeleton(2);
    try {
      const data = state.courseId ? await api("/api/assignments?course_id=" + state.courseId + "&size=50") : { list: [] };
      state.assignments = data.list;
      if (!data.list.length) { box.innerHTML = emptyState("暂无作业"); return; }
      box.innerHTML = "";
      data.list.forEach((a) => {
        const b = document.createElement("button");
        b.className = "item";
        const done = a.progress ? a.progress.submitted : 0;
        const total = a.progress ? a.progress.students : 0;
        b.innerHTML = `<div class="item-title">${esc(a.title)}</div>
          <div class="item-sub"><span class="badge${a.type === "EXAM" ? " guide" : ""}">${esc(a.type_label)}</span>
            <span>已交 ${done}/${total}</span>
            ${done && done === total ? '<span class="badge ok">全部提交</span>' : ""}</div>`;
        b.onclick = () => loadSubmissionsFor(a);
        box.appendChild(b);
      });
    } catch (e) {
      box.innerHTML = emptyState(e.message);
    }
  }

  async function loadSubmissionsFor(a) {
    document.querySelectorAll("#reviewList .item").forEach((el, i) =>
      el.classList.toggle("active", state.assignments[i] && state.assignments[i].id === a.id));
    const panel = document.getElementById("reviewPanel");
    panel.onkeydown = null;
    panel.innerHTML = skeleton(3);
    try {
      const data = await api("/api/assignments/" + a.id + "/submissions?size=100");
      if (!data.list.length) { panel.innerHTML = emptyState("该作业暂无提交"); return; }
      const reviewed = data.list.filter((s) => s.reviewed).length;
      const published = data.list.filter((s) => s.published).length;
      panel.innerHTML = `<div class="card-head"><h3>${esc(a.title)}</h3><span class="badge">共 ${data.total} 份提交</span></div>
        <div class="progress-strip">
          <div class="ps-top"><span class="ps-label">复核进度</span><span class="ps-val">已复核 ${reviewed} / ${data.list.length} · 已发布 ${published}</span></div>
          <div class="bar"><i style="width:${Math.round((reviewed / data.list.length) * 100)}%"></i></div>
        </div>
        <div class="table-wrap"><table><thead><tr><th>学生</th><th>状态</th><th class="num">总分</th><th>复核</th><th>发布</th><th></th></tr></thead><tbody>
        ${data.list.map((s) => `<tr>
          <td>${esc(s.account)}</td>
          <td><span class="badge">${esc(label(SUBMISSION_STATUS, s.status, s.status))}</span>${s.is_draft ? " 草稿" : ""}</td>
          <td class="num">${s.total_score ?? "—"}</td>
          <td>${s.reviewed ? '<span class="badge ok">已复核</span>' : '<span class="badge guide">未复核</span>'}</td>
          <td>${s.published ? '<span class="badge brand">已发布</span>' : '<span class="muted">未发布</span>'}</td>
          <td class="actions">${s.grading_id ? `<button class="ghost mini" data-review="${s.grading_id}" data-sub="${s.submission_id}">${s.published ? "查看" : "复核"}</button>` : `<button class="ghost mini" data-precheck="${s.submission_id}">AI 预批改</button>`}</td>
        </tr>`).join("")}
        </tbody></table></div>`;
      panel.querySelectorAll("[data-precheck]").forEach((btn) => {
        btn.onclick = () => runPrecheck(btn.dataset.precheck, a.id);
      });
      panel.querySelectorAll("[data-review]").forEach((btn) => {
        btn.onclick = () => openReview(btn.dataset.review, btn.dataset.sub, a);
      });
    } catch (e) {
      panel.innerHTML = emptyState(e.message);
    }
  }

  async function runPrecheck(submissionId, assignmentId) {
    try {
      toast("AI 预批改中…", 6000);
      const r = await api("/api/submissions/" + submissionId + "/precheck", { method: "POST" });
      toast(r.discarded ? ("转人工评分，" + r.reason) : "预批改完成，请复核", 4000);
      const a = state.assignments.find((x) => x.id === assignmentId);
      if (a) loadSubmissionsFor(a);
    } catch (e) { toast(e.message); }
  }

  async function openReview(gradingId, submissionId, assignment) {
    const panel = document.getElementById("reviewPanel");
    panel.onkeydown = null;
    panel.innerHTML = skeleton(4);
    try {
      const s = await api("/api/submissions/" + submissionId);
      const g = s.grading || {};
      const items = g.items || [];
      const manual = g.precheck_status === "FALLBACK";
      const answers = readAnswers(s.content);
      const answerLines = items.filter((it) => it.question_id).map((it) =>
        `${it.dimension}　${answers.objective[it.question_id] || "未作答"}`);
      if (answers.text) answerLines.push(answers.text);
      const locked = !!g.published;
      const dis = locked ? " disabled" : "";
      panel.innerHTML = `
        <div class="ai-label warn">AI 预批改，以教师复核为准</div>
        ${locked ? '<p class="tiny" style="margin:-4px 0 12px">该成绩已发布，复核面板为只读；如需改动请走成绩申诉流程。</p>' : ""}
        <div class="review-grid">
          <div>
            <h3 style="margin-top:0">原作答</h3>
            <div class="answer-box">${esc(answerLines.join("\n") || "（无文本内容）")}</div>
            ${s.file_path ? '<button class="ghost mini" data-download>下载作答附件</button>' : ""}
          </div>
          <div>
            <h3 style="margin-top:0">${manual ? "人工分项评分" : "AI 分项结果"}</h3>
            <div class="table-wrap"><table><thead><tr><th>维度</th><th class="num">得分 / 满分</th><th>判定理由</th></tr></thead><tbody>
            ${items.map((it, i) => `<tr><td>${esc(it.dimension)}</td>
              <td class="num score"><input class="score-input" data-idx="${i}" data-ai="${esc(it.score)}" type="number" step="any" required min="0" max="${esc(it.max_score)}" value="${esc(it.score)}"${dis}> / ${esc(it.max_score)}</td>
              <td class="tiny">${esc(it.reason || "")}</td></tr>`).join("")}
            </tbody></table></div>
            ${locked ? "" : '<p class="tiny" style="margin:8px 0 0">请逐项确认得分，保存复核后方可发布。</p>'}
            <div class="total-box" style="margin-top:12px">
              <span class="tb-label">总分</span>
              <input class="score-input" id="reviewTotal" data-ai="${g.total_score ?? 0}" type="number" step="0.5" value="${g.total_score ?? 0}" readonly${dis}>
              <span class="tb-label">/ ${esc(assignment.total_score)}</span>
              <span class="tiny" style="margin-left:auto">由分项自动汇总</span>
            </div>
            <label class="side-label" style="display:block;margin:14px 0 6px;padding:0">总评语</label>
            <textarea id="reviewComment" class="control" rows="3"${dis}>${esc(g.comment || "")}</textarea>
            <div id="reviewDiff"></div>
          </div>
        </div>
        ${locked ? "" : `
        <div class="review-bar">
          <span class="tiny">Ctrl + Enter 保存复核</span>
          <span class="spacer"></span>
          <button class="ghost" id="btnPublish">发布成绩</button>
          <button class="primary" id="btnSaveReview">保存复核</button>
        </div>`}`;

      bindDownload(panel, s);
      if (locked) return;
      const pubBtn = document.getElementById("btnPublish");
      const saveBtn = document.getElementById("btnSaveReview");
      pubBtn.disabled = !g.reviewed;
      const markDirty = () => { pubBtn.disabled = true; };
      document.getElementById("reviewComment").oninput = markDirty;
      const save = async () => {
        if (saveBtn.disabled) return;
        const invalid = panel.querySelector("[data-idx]:invalid");
        if (invalid) { invalid.reportValidity(); return; }
        saveBtn.disabled = true;
        const newItems = items.map((it, i) => {
          const inp = panel.querySelector('[data-idx="' + i + '"]');
          return { ...it, score: Number(inp.value) || 0 };
        });
        try {
          const r = await api("/api/grading/" + gradingId + "/review", {
            method: "PUT",
            body: {
              items: newItems,
              comment: document.getElementById("reviewComment").value,
              total_score: Number(document.getElementById("reviewTotal").value),
            },
          });
          pubBtn.disabled = false;
          const diffBox = document.getElementById("reviewDiff");
          diffBox.innerHTML = r.diff.length
            ? `<div class="diff-list"><div class="tiny">修改留痕（${r.diff.length}）</div>${
                r.diff.map((d) => `<div class="diff-item"><span>${esc(d.dimension)}</span><span>${esc(d.before)}</span><span class="arrow">→</span><b>${esc(d.after)}</b></div>`).join("")}</div>`
            : '<p class="tiny" style="margin-top:10px">本次复核未修改 AI 结果</p>';
          toast("已保存复核结果（学生暂不可见，需发布）");
        } catch (e) { toast(e.message); }
        finally { saveBtn.disabled = false; }
      };

      const totalEl = document.getElementById("reviewTotal");
      const recalc = () => {
        let sum = 0;
        panel.querySelectorAll("[data-idx]").forEach((inp) => sum += Number(inp.value) || 0);
        markDirty();
        totalEl.value = Math.round(sum * 100) / 100;
        totalEl.classList.toggle("modified", String(totalEl.value) !== String(totalEl.dataset.ai));
      };
      panel.querySelectorAll("[data-idx]").forEach((inp) => {
        inp.addEventListener("input", () => {
          inp.classList.toggle("modified", String(inp.value) !== String(inp.dataset.ai));
          recalc();
        });
      });

      saveBtn.onclick = save;
      pubBtn.onclick = async () => {
        try {
          await api("/api/grading/" + gradingId + "/publish", { method: "POST" });
          toast("成绩已发布");
          const a = state.assignments.find((x) => x.id === assignment.id);
          if (a) loadSubmissionsFor(a);
        } catch (e) { toast(e.message); }
      };

      panel.onkeydown = (e) => {
        if ((e.ctrlKey || e.metaKey) && e.key === "Enter") { e.preventDefault(); save(); }
      };
      const first = panel.querySelector(".score-input");
      if (first) first.focus();
    } catch (e) {
      panel.innerHTML = emptyState(e.message);
    }
  }

  /* ---------------- 审核 ---------------- */
  async function loadModeration() {
    const body = document.getElementById("moderationBody");
    body.innerHTML = skeleton(2);
    try {
      const data = await api("/api/moderation/queue?status=PENDING");
      if (!data.list.length) { body.innerHTML = `<div class="card">${emptyState("审核队列为空", "命中规则的高风险内容会进入这里。")}</div>`; return; }
      body.innerHTML = `<div class="card-head"><h3>待处置</h3><span class="badge">${data.total} 条</span></div>
        <div class="queue">${data.list.map((r) => `
        <div class="queue-item" data-id="${r.id}">
          <div class="qi-head">
            <span class="badge ${r.layer === "OUTPUT" ? "refuse" : "guide"}">${esc(label(MOD_LAYER, r.layer, r.layer))}</span>
            <span class="badge">${esc(label(MOD_TARGET, r.target_type, r.target_type))} #${esc(r.target_id)}</span>
            <span class="tiny">${esc(r.reason || "—")}</span>
            <span class="qi-time">${esc(fmtTime(r.created_at, true))}</span>
          </div>
          <div class="qi-excerpt">${esc(r.content_excerpt || "（无内容摘录）")}</div>
          ${r.readonly ? '<p class="tiny" style="margin:10px 0 0">当前角色为只读</p>' : `
          <div class="qi-actions">
            <input class="control" placeholder="处置说明（可留空）">
            <button class="ghost" data-decide="REJECT">驳回</button>
            <button class="primary" data-decide="APPROVE">通过</button>
          </div>`}
        </div>`).join("")}</div>`;

      body.querySelectorAll(".queue-item").forEach((card) => {
        const note = card.querySelector("input");
        card.querySelectorAll("[data-decide]").forEach((btn) => {
          btn.onclick = async () => {
            const decision = btn.dataset.decide;
            card.querySelectorAll("button").forEach((b) => (b.disabled = true));
            try {
              await api("/api/moderation/" + card.dataset.id + "/review", {
                method: "POST", body: { decision, note: note ? note.value.trim() : "" },
              });
              toast(decision === "APPROVE" ? "已通过" : "已驳回");
              loadModeration();
            } catch (e) {
              toast(e.message);
              card.querySelectorAll("button").forEach((b) => (b.disabled = false));
            }
          };
        });
      });
    } catch (e) {
      body.innerHTML = `<div class="card">${emptyState(e.message)}</div>`;
    }
  }

  /* ---------------- 运营 ---------------- */
  async function loadOps(kind = "usage") {
    setSeg("opsTabs", kind);
    const body = document.getElementById("opsBody");
    body.innerHTML = skeleton(3);
    try {
      if (kind === "usage") {
        const d = await api("/api/usage/summary?days=30");
        body.innerHTML = `
          <div class="kpis">
            <div class="kpi metric"><span class="v">${fmtInt(d.total_calls)}</span><span class="k">调用次数（近 ${esc(d.window_days)} 天）</span></div>
            <div class="kpi metric"><span class="v">${fmtInt(d.total_tokens)}</span><span class="k">Token 总量</span></div>
            <div class="kpi metric accent"><span class="v">${fmtMoney(d.total_cost_cny)}</span><span class="k">估算成本</span></div>
          </div>
          <div class="card"><h3>按场景</h3>
            <div class="table-wrap"><table><thead><tr><th>场景</th><th class="num">调用</th><th class="num">Prompt</th><th class="num">Completion</th><th class="num">平均耗时</th><th class="num">错误</th><th class="num">成本</th></tr></thead><tbody>
            ${d.by_scene.map((s) => `<tr><td>${esc(s.scene)}</td><td class="num">${fmtInt(s.calls)}</td><td class="num">${fmtInt(s.prompt_tokens)}</td>
              <td class="num">${fmtInt(s.completion_tokens)}</td><td class="num">${fmtInt(s.avg_latency_ms)}ms</td>
              <td class="num">${s.errors ? `<span class="badge refuse">${fmtInt(s.errors)}</span>` : "0"}</td><td class="num">${fmtMoney(s.cost_cny)}</td></tr>`).join("")
              || '<tr><td colspan="7" class="muted">暂无调用记录</td></tr>'}
            </tbody></table></div>
          </div>
          <div class="card"><h3>提示词版本</h3>
            <div class="table-wrap"><table><thead><tr><th>版本</th><th class="num">调用次数</th></tr></thead><tbody>
            ${d.prompt_versions.map((p) => `<tr><td>${esc(p.prompt_version || "—")}</td><td class="num">${fmtInt(p.calls)}</td></tr>`).join("")
              || '<tr><td colspan="2" class="muted">暂无</td></tr>'}
            </tbody></table></div>
          </div>`;
      } else if (kind === "audit") {
        const d = await api("/api/audit-logs?size=100");
        body.innerHTML = `<div class="card"><h3>审计日志（${fmtInt(d.total)}）</h3>
          <div class="table-wrap"><table><thead><tr><th>时间</th><th>账号</th><th>动作</th><th>对象</th><th>结果</th><th>详情</th></tr></thead><tbody>
          ${d.list.map((r) => `<tr><td class="tiny num">${esc(fmtTime(r.created_at, true))}</td>
            <td>${esc(r.account || "—")}</td><td>${esc(label(AUDIT_ACTION, r.action, r.action))}</td>
            <td class="tiny">${esc((label(TARGET_TYPE, r.target_type, r.target_type) || "") + (r.target_id ? " #" + r.target_id : ""))}</td>
            <td>${r.result === "DENIED" ? '<span class="badge refuse">拒绝</span>' : `<span class="badge ok">${esc(label(AUDIT_RESULT, r.result, r.result))}</span>`}</td>
            <td class="tiny mono">${esc((r.detail || "").slice(0, 60))}</td></tr>`).join("")}
          </tbody></table></div></div>`;
      } else {
        const d = await api("/api/health");
        body.innerHTML = `<div class="card"><h3>模型适配层状态</h3>
          <pre class="code-block">${esc(JSON.stringify(d.llm, null, 2))}</pre>
          <p class="tiny" style="margin-top:12px">检索相似度阈值：${esc(d.kb_threshold)}（低于该值不进入生成，直接提示未找到）</p></div>`;
      }
    } catch (e) {
      body.innerHTML = `<div class="card">${emptyState(e.message)}</div>`;
    }
  }

  /* ---------------- 事件 ---------------- */
  function bindEvents() {
    document.querySelectorAll(".tab").forEach((t) => {
      t.onclick = () => switchView(t.dataset.view);
    });
    document.getElementById("btnMenu").onclick = openDrawer;
    document.getElementById("btnCloseSide").onclick = closeDrawer;
    document.getElementById("scrim").onclick = closeDrawer;
    document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeDrawer(); });

    document.getElementById("courseSelect").onchange = async (e) => {
      state.courseId = Number(e.target.value) || null;
      resetChat();
      await refreshKbStatus();
      await loadConversations();
      state.currentAssignment = null;
      document.getElementById("assignmentDetail").textContent = "请选择作业。";
      document.getElementById("reviewPanel").textContent = "请选择作业。";
      switchView(document.querySelector(".tab.active")?.dataset.view || defaultView());
    };
    document.getElementById("btnNewConv").onclick = () => { switchView("chat"); resetChat(); };
    document.getElementById("classSelect").onchange = (e) => loadClassReport(e.target.value);

    document.getElementById("chatEmpty").addEventListener("click", (e) => {
      const s = e.target.closest(".suggest");
      if (!s) return;
      const input = document.getElementById("questionInput");
      input.value = s.textContent.trim();
      document.getElementById("charCount").textContent = input.value.length + " / 1000";
      input.focus();
    });

    document.getElementById("btnGuardian").onclick = async (e) => {
      const btn = e.currentTarget;
      btn.disabled = true;
      try {
        const result = await api("/api/auth/guardian-confirm", { method: "POST" });
        state.user.guardian_confirmed = result.guardian_confirmed;
        updateChatAccess();
        document.getElementById("questionInput").focus();
      } catch (error) { toast(error.message); }
      finally { btn.disabled = false; }
    };
    document.getElementById("chatForm").onsubmit = sendQuestion;
    const qInput = document.getElementById("questionInput");
    qInput.addEventListener("input", () => {
      document.getElementById("charCount").textContent = qInput.value.length + " / 1000";
      qInput.style.height = "auto";
      qInput.style.height = Math.min(qInput.scrollHeight, 180) + "px";
    });
    qInput.addEventListener("keydown", (e) => {
      if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); document.getElementById("chatForm").requestSubmit(); }
    });
    document.getElementById("cpClose").onclick = () => document.getElementById("citationPanel").hidden = true;

    document.getElementById("chatScroll").addEventListener("click", async (e) => {
      const t = e.target.closest(".cite-ref");
      if (t) {
        const msg = t.closest(".msg");
        showCitations(t.dataset.marker, (msg && msg._citations) || lastCitations);
        return;
      }
      const fb = e.target.closest("[data-fb]");
      if (fb) {
        try {
          await api("/api/chat/" + fb.dataset.mid + "/feedback", {
            method: "POST", body: { rating: fb.dataset.fb },
          });
          toast("感谢反馈");
          fb.parentElement.querySelectorAll("button").forEach((b) => (b.disabled = true));
        } catch (err) { toast(err.message); }
      }
    });

    document.getElementById("btnLogout").onclick = () => {
      document.cookie = "edu_token=; path=/; max-age=0";
      location.href = "/login";
    };
    document.getElementById("btnMastery").onclick = () => loadAnalytics("mastery");
    document.getElementById("btnReport").onclick = () => loadAnalytics("report");
    document.getElementById("btnMistakes").onclick = () => loadAnalytics("mistakes");
    document.getElementById("btnUsage").onclick = () => loadOps("usage");
    document.getElementById("btnAudit").onclick = () => loadOps("audit");
    document.getElementById("btnLlmStatus").onclick = () => loadOps("llm");
  }

  boot();
})();
