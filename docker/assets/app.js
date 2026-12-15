/* Interstellar Rift admin panel — Vue 3, no build step.
 *
 * Vue is vendored (/assets/vue.global.prod.js) because a gameserver on a LAN
 * frequently has no route to the internet. Everything else here is plain
 * fetch() against the API documented in admin.py.
 */
const { createApp, ref, reactive, computed, onMounted, onUnmounted, nextTick } = Vue;

/* ------------------------------------------------------------------ utils */
const fmtBytes = (n) => {
  if (n == null) return "—";
  const u = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
  return (i === 0 ? n : n.toFixed(n >= 100 ? 0 : 1)) + " " + u[i];
};

const fmtTime = (sec) => {
  if (!sec) return "—";
  const d = new Date(sec * 1000);
  const p = (x) => String(x).padStart(2, "0");
  return d.getFullYear() + "-" + p(d.getMonth() + 1) + "-" + p(d.getDate()) +
         " " + p(d.getHours()) + ":" + p(d.getMinutes());
};

const fmtAge = (sec) => {
  if (sec == null) return "";
  if (sec < 60) return sec + " 秒前";
  if (sec < 3600) return Math.floor(sec / 60) + " 分钟前";
  return Math.floor(sec / 3600) + " 小时前";
};

createApp({
  setup() {
    /* ------------------------------------------------------------- state */
    const tab = ref("status");
    const status = ref(null);
    const statusError = ref("");
    const toasts = reactive([]);

    const steam = reactive({
      user: "", password: "", job: { state: "idle", lines: [], total: 0 },
      busy: false, timer: null,
    });

    const logs = reactive({
      sources: [], name: "", offset: 0, text: "", paused: false, timer: null,
      error: "",
    });

    const server = reactive({
      file: "", items: [], other: [], groups: [], pending: {},
      filter: "", loaded: false, error: "", saving: false,
    });

    const cfgFiles = reactive({ list: [], current: "", content: "", error: "", saving: false });
    const backups = ref([]);

    // Console: tail for the status page, and a command line on the logs page.
    const con = reactive({ lines: [], cmd: "", sending: false, busy: false, restarting: false, timer: null });

    /* ------------------------------------------------------------- toasts */
    const toast = (text, kind) => {
      const t = { id: Date.now() + Math.random(), text, kind: kind || "ok" };
      toasts.push(t);
      setTimeout(() => {
        const i = toasts.findIndex((x) => x.id === t.id);
        if (i >= 0) toasts.splice(i, 1);
      }, 4200);
    };

    /* ---------------------------------------------------------------- api */
    const api = async (path, opts) => {
      const res = await fetch(path, Object.assign({ credentials: "same-origin" }, opts || {}));
      if (res.status === 401) {
        throw new Error("认证失败 — 刷新页面重新登录");
      }
      const type = res.headers.get("Content-Type") || "";
      const body = type.includes("application/json") ? await res.json() : await res.text();
      if (!res.ok) {
        const msg = (body && body.error) ? body.error : ("HTTP " + res.status);
        throw new Error(msg);
      }
      return body;
    };

    /* ------------------------------------------------------------- status */
    const loadStatus = async () => {
      try {
        status.value = await api("/api/status");
        statusError.value = "";
      } catch (e) {
        statusError.value = e.message;
      }
    };

    const runState = computed(() => {
      if (!status.value) return { cls: "wait", text: "连接中…" };
      if (status.value.running) return { cls: "on", text: "服务端运行中" };
      if (status.value.game_installed) return { cls: "off", text: "已停止" };
      return { cls: "wait", text: "等待安装" };
    });

    const diskPct = computed(() => {
      const m = status.value && status.value.memory;
      if (!m || !m.limit) return 0;
      return Math.min(100, Math.round((m.used / m.limit) * 100));
    });

    // The save directory is what actually grows; the volume's free space is a
    // hosting detail and was less useful than this.
    const saveText = computed(() => {
      const s = status.value && status.value.save;
      if (!s || s.bytes == null) return "—";
      return fmtBytes(s.bytes);
    });

    const memoryText = computed(() => {
      const m = status.value && status.value.memory;
      if (!m) return "—";
      return fmtBytes(m.used) + (m.limit ? " / " + fmtBytes(m.limit) : "");
    });

    const pendingCount = computed(() => Object.keys(server.pending).length);

    // A panel started in observation mode must not offer controls it cannot use.
    const readonly = computed(() => !!(status.value && status.value.readonly));

    // Keys the panel queued because the server was running when they were saved.
    // They are re-applied by the entrypoint just before the next start, which is
    // what makes the restart button actually apply an edit made while running.
    const pendingConfig = computed(() => (status.value && status.value.pending_config) || []);

    /* --------------------------------------------------------- server cfg */
    const loadServer = async () => {
      try {
        const d = await api("/api/server");
        server.file = d.file;
        server.items = d.items;
        server.other = d.other;
        server.groups = d.groups;
        server.pending = {};
        server.loaded = true;
        server.error = "";
      } catch (e) {
        server.error = e.message;
      }
    };

    const matches = (it) => {
      const f = server.filter.trim().toLowerCase();
      if (!f) return true;
      return (it.name || "").toLowerCase().includes(f) ||
             (it.label || "").toLowerCase().includes(f) ||
             (it.desc || "").toLowerCase().includes(f);
    };

    const groupedItems = computed(() => {
      const out = [];
      const byGroup = {};
      server.items.filter(matches).forEach((it) => {
        (byGroup[it.group] = byGroup[it.group] || []).push(it);
      });
      server.groups.forEach((g) => {
        if (byGroup[g]) out.push({ name: g, items: byGroup[g] });
      });
      // Anything the metadata table does not know about still has to be visible.
      if (server.other.length) {
        const rest = server.other.filter(matches);
        if (rest.length) out.push({ name: "未翻译", items: rest, raw: true });
      }
      return out;
    });

    const setField = (it, value) => {
      if (it.ro) return;
      if (value === it.value) delete server.pending[it.name];
      else server.pending[it.name] = value;
    };

    // The inputs bind to this, not to it.value. With a one-way :value binding the
    // DOM edit lived only in the DOM, and any re-render (the status poll runs
    // every 5 seconds) patched the box back to the stored value -- the field
    // visibly snapped back while typing.
    const valueOf = (it) => (
      Object.prototype.hasOwnProperty.call(server.pending, it.name)
        ? server.pending[it.name]
        : it.value
    );

    const isDirty = (it) => Object.prototype.hasOwnProperty.call(server.pending, it.name);

    const resetPending = () => { server.pending = {}; };

    const saveServer = async () => {
      const changes = Object.assign({}, server.pending);
      if (!Object.keys(changes).length) return;
      server.saving = true;
      try {
        const r = await api("/api/server", {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ changes }),
        });
        toast("已保存 " + r.applied + " 项" + (r.backup ? ",备份 " + r.backup : ""), "ok");
        if (r.note) toast(r.note, r.queued ? "warn" : "err");
        await loadServer();
        // Refresh so the "queued" badge reflects the new queue.
        await loadStatus();
      } catch (e) {
        toast("保存失败:" + e.message, "err");
      } finally {
        server.saving = false;
      }
    };

    /* ------------------------------------------------------------- config */
    const loadConfigFiles = async () => {
      try {
        const d = await api("/api/config");
        cfgFiles.list = d.files || [];
        if (!cfgFiles.current && cfgFiles.list.length) cfgFiles.current = cfgFiles.list[0].name;
        const cur = cfgFiles.list.find((f) => f.name === cfgFiles.current) || cfgFiles.list[0];
        cfgFiles.content = cur ? (cur.content || "") : "";
        cfgFiles.error = "";
      } catch (e) {
        cfgFiles.error = e.message;
      }
    };

    const pickConfig = (name) => {
      cfgFiles.current = name;
      const f = cfgFiles.list.find((x) => x.name === name);
      cfgFiles.content = f ? (f.content || "") : "";
    };

    const saveConfigFile = async () => {
      try {
        JSON.parse(cfgFiles.content);
      } catch (e) {
        toast("JSON 无效:" + e.message, "err");
        return;
      }
      cfgFiles.saving = true;
      try {
        const r = await api("/api/config/" + encodeURIComponent(cfgFiles.current), {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: cfgFiles.content,
        });
        toast("已保存" + (r.backup ? ",备份 " + r.backup : ""), "ok");
        await loadConfigFiles();
      } catch (e) {
        toast("保存失败:" + e.message, "err");
      } finally {
        cfgFiles.saving = false;
      }
    };

    /* ---------------------------------------------------------------- logs */
    const loadLogSources = async () => {
      try {
        const d = await api("/api/logs");
        logs.sources = d.logs || [];
        if (!logs.name && logs.sources.length) {
          logs.name = logs.sources[0];
          logs.offset = 0;
          logs.text = "";
        }
      } catch (e) {
        logs.error = e.message;
      }
    };

    const pickLog = (name) => {
      logs.name = name;
      logs.offset = 0;
      logs.text = "";
    };

    const pollLog = async () => {
      if (logs.paused || !logs.name) return;
      try {
        const d = await api("/api/logs/" + encodeURIComponent(logs.name) + "?offset=" + logs.offset);
        if (d.data) logs.text += d.data;
        logs.offset = d.offset;
        logs.error = "";
        await nextTick();
        const el = document.getElementById("logview");
        if (el && !logs.paused) el.scrollTop = el.scrollHeight;
      } catch (e) {
        logs.error = e.message;
      }
    };

    /* --------------------------------------------------------------- steam */
    const pollJob = async () => {
      try {
        const d = await api("/api/steam/job");
        steam.job = d;
        if (d.state !== "running" && steam.timer) {
          clearInterval(steam.timer);
          steam.timer = null;
          if (d.state === "done") {
            toast("下载完成", "ok");
            loadStatus();
          }
          if (d.state === "failed") toast("下载失败 (exit " + d.rc + ")", "err");
        }
      } catch (e) { /* the panel keeps polling */ }
    };

    const submitLogin = async () => {
      if (!steam.user.trim() || !steam.password) {
        toast("账号和密码都要填", "err");
        return;
      }
      steam.busy = true;
      try {
        await api("/api/steam/login", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ user: steam.user.trim(), password: steam.password }),
        });
        steam.password = "";           // drop it from the DOM immediately
        toast("已提交,现在去手机上批准", "warn");
        if (!steam.timer) steam.timer = setInterval(pollJob, 1500);
        await pollJob();
      } catch (e) {
        toast(e.message, "err");
      } finally {
        steam.busy = false;
      }
    };

    const cancelLogin = async () => {
      try { await api("/api/steam/cancel", { method: "POST" }); toast("已取消", "warn"); }
      catch (e) { toast(e.message, "err"); }
    };

    const jobRunning = computed(() => steam.job && steam.job.state === "running");

    // Joined here rather than in the template: the template is itself a JS
    // template literal, so a \n inside it is consumed by JavaScript before Vue
    // ever sees the expression, which leaves an unterminated string literal and
    // fails the compile. The whole page then renders blank.
    const steamText = computed(() => {
      const lines = (steam.job && steam.job.lines) || [];
      return lines.length ? lines.join("\n") : "(还没有开始)";
    });

    /* -------------------------------------------------------------- backups */
    const loadBackups = async () => {
      try {
        const d = await api("/api/backups");
        backups.value = d.backups || [];
      } catch (e) {
        toast(e.message, "err");
      }
    };

    // Joined in setup, never in the template: a \n inside the template literal
    // is consumed by JavaScript before Vue sees it (that is what blanked the
    // page once already).
    const consoleText = computed(() => {
      const lines = con.lines || [];
      if (lines.length) return lines.join("\n");
      return (status.value && status.value.game_installed) ? "(还没有输出)" : "(游戏未安装)";
    });

    /* -------------------------------------------------------------- console */
    const loadConsole = async () => {
      try {
        const d = await api("/api/console?lines=200");
        con.lines = d.lines || [];
        con.busy = !d.alive;
      } catch (e) { /* leave the previous lines in place */ }
    };

    const sendCommand = async () => {
      const cmd = con.cmd.trim();
      if (!cmd) return;
      con.sending = true;
      try {
        await api("/api/console", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ command: cmd }),
        });
        con.cmd = "";
        toast("已发送:" + cmd, "ok");
        setTimeout(loadConsole, 600);
      } catch (e) {
        toast("发送失败:" + e.message, "err");
      } finally {
        con.sending = false;
      }
    };

    const restartServer = async () => {
      if (!window.confirm("重启服务端?\n\n游戏会先存档再退出(默认 15 秒倒计时),然后由容器策略拉起。\n重启期间面板会短暂不可用。")) return;
      con.restarting = true;
      try {
        const r = await api("/api/restart", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ grace: 15 }),
        });
        toast(r.note || "已请求重启", "warn");
      } catch (e) {
        toast("重启失败:" + e.message, "err");
        con.restarting = false;
      }
    };

    /* ------------------------------------------------------------ lifecycle */
    let timerStatus = null;

    const switchTab = (t) => {
      tab.value = t;
      if (t === "server") loadServer();
      if (t === "config") loadConfigFiles();
      if (t === "backups") loadBackups();
      if (t === "logs") loadLogSources();
      if (t === "steam") pollJob();
    };

    onMounted(() => {
      loadStatus();
      timerStatus = setInterval(loadStatus, 5000);
      loadConsole();
      con.timer = setInterval(loadConsole, 3000);
      pollLog();
      logs.timer = setInterval(pollLog, 2000);
      pollJob();
    });

    onUnmounted(() => {
      if (timerStatus) clearInterval(timerStatus);
      if (logs.timer) clearInterval(logs.timer);
      if (steam.timer) clearInterval(steam.timer);
      if (con.timer) clearInterval(con.timer);
    });

    return {
      tab, switchTab, status, statusError, runState, diskPct,
      toasts, fmtBytes, fmtTime, fmtAge,
      saveText, memoryText, readonly, pendingConfig,
      con, sendCommand, restartServer, consoleText,
      server, loadServer, groupedItems, matches, setField, isDirty, valueOf,
      pendingCount, resetPending, saveServer,
      cfgFiles, loadConfigFiles, pickConfig, saveConfigFile,
      logs, pickLog,
      steam, submitLogin, cancelLogin, jobRunning, steamText,
      backups, loadBackups,
    };
  },

  template: `
<div class="shell">
  <header class="topbar">
    <div class="brand">
      <h1>Interstellar Rift</h1>
      <span class="sub">专用服务器面板</span>
    </div>
    <span class="pill" :class="runState.cls"><i class="dot"></i>{{ runState.text }}</span>
    <span class="pill" v-if="status && status.heartbeat_age != null">
      心跳 {{ fmtAge(status.heartbeat_age) }}
    </span>
    <span class="pill off" v-if="statusError">连接失败</span>
  </header>

  <nav class="tabs">
    <button :class="{active: tab==='status'}" @click="switchTab('status')">状态</button>
    <button :class="{active: tab==='server'}" @click="switchTab('server')">服务器配置</button>
    <button :class="{active: tab==='steam'}" @click="switchTab('steam')">下载</button>
    <button :class="{active: tab==='logs'}" @click="switchTab('logs')">日志</button>
    <button :class="{active: tab==='config'}" @click="switchTab('config')">配置文件</button>
    <button :class="{active: tab==='backups'}" @click="switchTab('backups')">备份</button>
  </nav>

  <main>
    <!-- ---------------------------------------------------------- status -->
    <section v-show="tab==='status'">
      <div class="grid" v-if="status">
        <div class="card">
          <div class="k">服务端</div>
          <div class="v" :class="status.running ? 'ok-t' : 'bad-t'">
            {{ status.running ? '运行中' : '已停止' }}
          </div>
          <div class="hint" v-if="status.heartbeat_age != null">心跳 {{ fmtAge(status.heartbeat_age) }}</div>
          <div class="hint" v-else>还没有收到心跳</div>
        </div>
        <div class="card">
          <div class="k">游戏文件</div>
          <div class="v" :class="status.game_installed ? 'ok-t' : 'bad-t'">
            {{ status.game_installed ? '已安装' : '未安装' }}
          </div>
          <div class="hint">服务器 ID {{ status.server_id || '—' }}</div>
        </div>
        <div class="card">
          <div class="k">存档占用</div>
          <div class="v sm">{{ saveText }}</div>
          <div class="hint" v-if="status.save">
            备份另占 {{ fmtBytes(status.save.backups_bytes) }}
          </div>
        </div>
        <div class="card">
          <div class="k">容器内存</div>
          <div class="v sm">{{ memoryText }}</div>
          <div class="meter" v-if="status.memory && status.memory.limit">
            <i :style="{width: diskPct + '%'}" :class="{hot: diskPct > 85}"></i>
          </div>
          <div class="hint" v-else>cgroup 未设上限</div>
        </div>
        <div class="card">
          <div class="k">备份</div>
          <div class="v">{{ (status.backups || []).length }} <span class="muted">个</span></div>
          <div class="hint" v-if="status.backups && status.backups.length">
            最近 {{ fmtTime(status.backups[status.backups.length-1].mtime) }}
          </div>
          <div class="hint" v-else>还没有备份</div>
        </div>
      </div>

      <div class="row" style="margin-top:4px">
        <button class="btn danger" :disabled="readonly || !status || !status.running || con.restarting"
                @click="restartServer">
          {{ con.restarting ? '重启中…' : '重启服务端' }}
        </button>
        <span class="muted" v-if="readonly">只读模式:此面板不能控制服务端</span>
        <span class="muted" v-else-if="status && status.restarting">
          <span class="spinner"></span> 正在重启(存档退出中)
        </span>
        <span class="muted" v-else>只重启游戏进程;面板和容器保持运行</span>
      </div>

      <div class="card" v-if="status && status.config_dir">
        <div class="k">配置目录</div>
        <div class="mono" style="word-break:break-all">{{ status.config_dir }}</div>
        <div class="hint" v-if="status.config_files && status.config_files.length">
          文件:{{ status.config_files.join('、') }}
        </div>
      </div>

      <div class="card" style="margin-top:14px">
        <div class="k" style="display:flex;align-items:center;gap:8px">
          游戏控制台
          <span class="muted" style="text-transform:none;letter-spacing:0">
            (最近 {{ con.lines.length }} 行,每 3 秒刷新)
          </span>
        </div>
        <pre class="console console-sm" id="consoleview">{{ consoleText }}</pre>
      </div>

      <p class="muted" style="margin-top:16px">
        面板只做观测与配置编辑;启停服务端请用
        <span class="mono">docker compose</span>。
      </p>
    </section>

    <!-- ---------------------------------------------------- server config -->
    <section v-show="tab==='server'">
      <div class="row">
        <input type="text" v-model="server.filter" placeholder="搜索配置项 / 键名 / 说明" style="width:280px">
        <span class="muted" v-if="server.loaded">{{ server.file }}</span>
        <span class="spinner" v-if="!server.loaded"></span>
        <span class="bad-t" v-if="server.error">{{ server.error }}</span>
      </div>

      <p class="muted" style="margin:0 0 14px">
        改完点「重启服务端」即可生效。服务端运行时会用内存里的配置覆盖此文件,
        所以改动会先排队,在下次启动前自动重新应用。
        <template v-if="pendingConfig.length">
          <br>当前排队 <b class="warn-t">{{ pendingConfig.length }} 项</b>:
          <span class="mono">{{ pendingConfig.slice(0, 4).join('、') }}{{ pendingConfig.length > 4 ? ' …' : '' }}</span>
        </template>
        <template v-if="readonly">
          <br><b class="warn-t">只读模式:这里只能查看,不能修改。</b>
        </template>
      </p>

      <div class="groups">
        <details class="group" v-for="g in groupedItems" :key="g.name" :open="!!server.filter || g.items.length <= 24">
          <summary>
            {{ g.name }}
            <span class="count">{{ g.items.length }} 项</span>
          </summary>
          <div class="fields">
            <div class="field" v-for="it in g.items" :key="it.name" :class="{dirty: isDirty(it)}">
              <div class="label">
                <div class="zh">{{ it.label || it.name }}</div>
                <div class="key">{{ it.name }}</div>
                <div class="desc" v-if="it.desc">{{ it.desc }}</div>
              </div>
              <div class="ctrl">
                <input v-if="it.type==='bool'" type="checkbox" :data-n="it.name" :checked="valueOf(it)"
                       :disabled="it.ro" @change="setField(it, $event.target.checked)">
                <input v-else-if="it.type==='int'" type="number" step="1" :data-n="it.name" :value="valueOf(it)"
                       :disabled="it.ro"
                       @input="setField(it, $event.target.value === '' ? it.value : parseInt($event.target.value, 10))">
                <input v-else-if="it.type==='float'" type="number" step="any" :data-n="it.name" :value="valueOf(it)"
                       :disabled="it.ro"
                       @input="setField(it, $event.target.value === '' ? it.value : parseFloat($event.target.value))">
                <input v-else-if="it.type==='str'" type="text" :data-n="it.name" :value="valueOf(it)"
                       :disabled="it.ro" @input="setField(it, $event.target.value)">
                <span v-else class="ro">复杂结构 — 到「配置文件」页签修改</span>
              </div>
            </div>
          </div>
        </details>
      </div>

      <div class="savebar" v-if="pendingCount">
        <b class="warn-t">{{ pendingCount }} 项待保存</b>
        <button class="btn primary" :disabled="readonly || server.saving" @click="saveServer">
          {{ server.saving ? '保存中…' : '保存改动' }}
        </button>
        <button class="btn" :disabled="server.saving" @click="resetPending">撤销</button>
      </div>
    </section>

    <!-- ------------------------------------------------------------ steam -->
    <section v-show="tab==='steam'">
      <div class="card" style="margin-bottom:14px">
        <div class="k">Steam 登录并下载游戏</div>
        <p class="muted" style="margin:8px 0 14px">
          密码只用于登录这一步,用完即弃 —— 不写盘、不进 <span class="mono">.env</span>、不进容器日志。
          登录成功后留下 sentry 文件,之后的下载和更新都不再需要密码。
        </p>
        <div class="row">
          <input type="text" v-model="steam.user" placeholder="Steam 账号"
                 autocomplete="username" style="width:210px">
          <input type="password" v-model="steam.password" placeholder="密码"
                 autocomplete="current-password" style="width:210px">
          <button class="btn primary" :disabled="readonly || steam.busy || jobRunning" @click="submitLogin">
            {{ steam.busy ? '提交中…' : '登录并下载' }}
          </button>
          <button class="btn danger" :disabled="readonly || !jobRunning" @click="cancelLogin">取消</button>
        </div>
        <p class="muted" style="margin:12px 0 0">
          点下按钮后<b>立刻去手机上的 Steam App 点「批准」</b> —— 等待窗口只有一分钟左右。
        </p>
        <p class="muted" v-if="jobRunning" style="margin-top:8px">
          <span class="spinner"></span>
          {{ steam.job.phase === 'login' ? '等待手机批准 / 登录中' : '下载中' }}
        </p>
      </div>
      <pre class="console">{{ steamText }}</pre>
    </section>

    <!-- ------------------------------------------------------------- logs -->
    <section v-show="tab==='logs'">
      <div class="row">
        <select :value="logs.name" @change="pickLog($event.target.value)">
          <option v-for="s in logs.sources" :key="s" :value="s">{{ s }}</option>
        </select>
        <button class="btn" @click="logs.paused = !logs.paused">
          {{ logs.paused ? '继续' : '暂停' }}
        </button>
        <button class="btn" @click="logs.text=''">清屏</button>
        <span class="muted">已读 {{ fmtBytes(logs.offset) }}</span>
        <span class="bad-t" v-if="logs.error">{{ logs.error }}</span>
      </div>
      <pre class="console" id="logview">{{ logs.text || '(等待数据)' }}</pre>

      <div class="cmdline">
        <span class="prompt">$</span>
        <input type="text" v-model="con.cmd" :disabled="readonly || con.busy || con.sending"
               :placeholder="readonly ? '只读模式,不能发送命令' : '向游戏控制台发送命令,例如 help、save、quitTimer 30'"
               @keyup.enter="sendCommand">
        <button class="btn primary" :disabled="readonly || con.busy || con.sending || !con.cmd.trim()"
                @click="sendCommand">
          {{ con.sending ? '发送中…' : '发送' }}
        </button>
      </div>
      <p class="muted" style="margin-top:8px" v-if="readonly">只读模式:这个面板只做观测。</p>
      <p class="muted" style="margin-top:8px" v-else-if="con.busy">服务端未运行,无法发送命令。</p>
      <p class="muted" style="margin-top:8px" v-else>
        命令直接送进游戏控制台(等同在 tmux 里输入)。<span class="mono">help</span> 可以列出全部命令。
      </p>
    </section>

    <!-- ------------------------------------------------------- config file -->
    <section v-show="tab==='config'">
      <div class="row">
        <select :value="cfgFiles.current" @change="pickConfig($event.target.value)">
          <option v-for="f in cfgFiles.list" :key="f.name" :value="f.name">{{ f.name }}</option>
        </select>
        <button class="btn primary" :disabled="readonly || cfgFiles.saving" @click="saveConfigFile">
          {{ cfgFiles.saving ? '保存中…' : '保存(先备份原文件)' }}
        </button>
        <span class="bad-t" v-if="cfgFiles.error">{{ cfgFiles.error }}</span>
      </div>
      <textarea v-model="cfgFiles.content" spellcheck="false"
        style="width:100%;height:calc(100vh - 280px);min-height:280px;font-family:var(--mono);font-size:12.5px;resize:vertical"
        :placeholder="cfgFiles.list.length ? '' : '没有找到配置文件'"></textarea>
      <p class="muted" style="margin-top:10px">
        保存前会校验 JSON;格式错误会被拒绝,不会写入。原文件保留为
        <span class="mono">.bak.&lt;时间戳&gt;</span>。
      </p>
    </section>

    <!-- ---------------------------------------------------------- backups -->
    <section v-show="tab==='backups'">
      <div class="row">
        <button class="btn" @click="loadBackups">刷新</button>
        <span class="muted">{{ backups.length }} 个归档</span>
      </div>
      <div class="wrap-tbl">
        <table class="tbl">
          <thead><tr><th>文件</th><th>大小</th><th>时间</th><th></th></tr></thead>
          <tbody>
            <tr v-for="b in backups" :key="b.name">
              <td class="mono">{{ b.name }}</td>
              <td>{{ fmtBytes(b.size) }}</td>
              <td class="muted">{{ fmtTime(b.mtime) }}</td>
              <td><a :href="'/api/backups/' + encodeURIComponent(b.name)">下载</a></td>
            </tr>
            <tr v-if="!backups.length"><td colspan="4" class="empty">还没有备份</td></tr>
          </tbody>
        </table>
      </div>
    </section>
  </main>

  <div class="toasts">
    <div v-for="t in toasts" :key="t.id" class="toast" :class="t.kind">{{ t.text }}</div>
  </div>
</div>
`,
}).mount("#app");
