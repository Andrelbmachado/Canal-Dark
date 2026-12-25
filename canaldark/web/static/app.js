"use strict";

// ---- constantes e utilitários ------------------------------------------------------

const TABS = ["captacao", "edicao", "publicacao"];
const STAGE = { captacao: "captação", edicao: "edição", publicacao: "publicação" };
const PLATFORMS = ["youtube", "instagram", "facebook", "tiktok"];
const NET = { youtube: "YouTube", instagram: "Instagram", facebook: "Facebook", tiktok: "TikTok" };
const ESTADO = {
  descoberto: "na fila", baixando: "baixando", baixado: "baixado", enviando: "enviando ao Drive",
  no_drive: "no Drive", separado: "separado", descendo: "descendo do Drive", pronto: "pronto para editar",
  editando: "editando", revisar: "revisar", editado: "editado", publicando: "publicando",
  publicado: "publicado", arquivando: "arquivando", arquivado: "arquivado", erro: "erro", descartado: "descartado",
};
const SELO = {  // o selo curto da moldura; o title traz o nome completo do estado
  ...ESTADO, enviando: "enviando", no_drive: "no Drive", descendo: "descendo", pronto: "pronto",
};
const SOURCE_KIND = {  // completa o rótulo da fonte ("busca: gta 6", "Pexels: cat", "@perfil")
  youtube_canal: "canal do YouTube", youtube_busca: "no YouTube", tiktok_perfil: "perfil do TikTok",
  instagram_perfil: "perfil do Instagram", pexels: "", pixabay: "",
};
const URL_SOURCES = ["youtube_canal", "tiktok_perfil", "instagram_perfil"];
const ACCOUNT = { conectada: "conectada", falta: "falta conectar",
                  expirada: "expirada: rode o comando e clique em Tentar de novo", ensaio: "só ensaio (falta conectar)" };
const WORKING = ["baixando", "enviando", "descendo", "editando", "publicando", "arquivando"];
const LOCKED = [...WORKING, "publicado", "arquivado", "descartado"];  // estilo e texto não mudam mais
const SENT = ["publicando", "publicado", "arquivando", "arquivado", "descartado"];  // destinos não mudam mais
const PAGE = 30;
const TZ = "America/Sao_Paulo";

const $ = (sel, el = document) => el.querySelector(sel);
const $$ = (sel, el = document) => [...el.querySelectorAll(sel)];
const store = {  // localStorage pode falhar (navegação privada): o painel funciona sem ele
  get(key) { try { return localStorage.getItem(key); } catch { return null; } },
  set(key, value) { try { localStorage.setItem(key, value); } catch { /* sem armazenamento */ } },
};
const narrow = () => matchMedia("(max-width: 899px)").matches;

function put(node, ...children) {  // como replaceChildren, mas ignora null (que viraria o texto "null")
  node.replaceChildren(...children.flat().filter((c) => c !== null && c !== undefined && c !== false));
}

function h(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") node.className = v;
    else if (k === "text") node.textContent = v;
    else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat()) if (c !== null && c !== undefined && c !== false) node.append(c);
  return node;
}

async function api(path, opts = {}) {
  const res = await fetch(path, { headers: { "Content-Type": "application/json" }, ...opts });
  const body = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(typeof body.detail === "string" ? body.detail : `erro ${res.status}`);
  return body;
}
const send = (method, path, data) => api(path, { method, body: JSON.stringify(data || {}) });
const post = (path, data) => send("POST", path, data);
const q = (params) => new URLSearchParams(params).toString();

function toast(msg, level = "info") {
  const el = h("div", { class: `aviso nivel-${level}`, role: level === "erro" ? "alert" : "status", text: msg });
  $("#avisos").append(el);
  setTimeout(() => el.remove(), level === "erro" ? 8000 : 4000);
}

async function copy(text, done) {
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    const area = h("textarea", { class: "copia" });
    area.value = text;
    document.body.append(area);
    area.select();
    document.execCommand("copy");
    area.remove();
  }
  toast(done);
}

function fmtNumber(n, digits = 1) {
  return Number(n || 0).toLocaleString("pt-BR", { maximumFractionDigits: digits });
}

function fmtBytes(n) {
  const units = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1024 && i < units.length - 1) { n /= 1024; i += 1; }
  return `${fmtNumber(n, n < 10 && i ? 1 : 0)} ${units[i]}`;
}

function fmtDuration(s) {
  if (!s) return "";
  const m = Math.floor(s / 60), r = Math.round(s % 60);
  return m ? `${m} min ${String(r).padStart(2, "0")} s` : `${r} s`;
}

const dayOf = (d) => d.toLocaleDateString("pt-BR", { timeZone: TZ });

function fmtSlot(iso) {
  if (!iso) return "sem horário";
  const when = new Date(iso), now = new Date();
  if (when <= new Date(now.getTime() + 60000)) return "agora";
  const time = when.toLocaleTimeString("pt-BR", { hour: "2-digit", minute: "2-digit", timeZone: TZ });
  if (dayOf(when) === dayOf(now)) return `hoje às ${time}`;
  if (dayOf(when) === dayOf(new Date(now.getTime() + 86400000))) return `amanhã às ${time}`;
  return `${when.toLocaleDateString("pt-BR", { day: "2-digit", month: "2-digit", timeZone: TZ })} às ${time}`;
}

// ---- estado do painel ---------------------------------------------------------------

const app = {
  state: { canais: [], pausas: [], etapas_pausadas: {}, pacotes: {}, estoque: {}, tendencias: [], drive: {} },
  styles: [],
  accounts: {},
  tab: "captacao",
  version: 0,  // muda quando estilos ou contas chegam: os controles dos cards são refeitos
};

const channel = () => $("#canal").value || null;
const channelInfo = (id) => app.state.canais.find((c) => c.id === id);
const channelName = (id) => channelInfo(id)?.nome || id;
const styleOf = (name) => app.styles.find((s) => s.nome === name);
const scopeChannels = () => (channel() ? [channel()] : app.state.canais.map((c) => c.id));

async function loadState() {
  try {
    app.state = await api("/api/state");
  } catch (e) {
    toast(`painel: ${e.message}`, "erro");
    return;
  }
  const sel = $("#canal");
  const known = new Set([...sel.options].map((o) => o.value));
  for (const c of app.state.canais) if (!known.has(c.id)) sel.add(new Option(c.nome, c.id));
  const remembered = store.get("canal");
  if (remembered && !sel.dataset.ready && known.size === 1 && channelInfo(remembered)) sel.value = remembered;
  sel.dataset.ready = "1";
  $("#ensaio").hidden = !app.state.ensaio;
  paintPauses();
  renderPacks();
  renderSidebarState();
  renderAccounts();
}

async function loadStyles() {
  try {
    app.styles = await api("/api/styles");
    app.version += 1;
    repaintCards();
  } catch (e) { toast(`painel: ${e.message}`, "erro"); }
}

async function loadAccounts() {
  try {
    app.accounts = await api("/api/accounts");
    app.version += 1;
    renderAccounts();
    repaintCards();
  } catch (e) { toast(`painel: ${e.message}`, "erro"); }
}

// ---- abas -----------------------------------------------------------------------------

function selectTab(tab, { focus = false } = {}) {
  if (!TABS.includes(tab)) tab = "captacao";
  app.tab = tab;
  for (const b of $$("[role=tab]")) {
    const on = b.dataset.aba === tab;
    b.setAttribute("aria-selected", on ? "true" : "false");
    b.tabIndex = on ? 0 : -1;
    if (on && focus) b.focus();
  }
  for (const t of TABS) $(`#painel-${t}`).hidden = t !== tab;
  store.set("aba", tab);
  if (location.hash !== `#${tab}`) history.replaceState(null, "", `#${tab}`);
  if (lists[tab].stale) loadList(tab);
  if (tab === "captacao") loadSources();
  if (tab === "edicao") loadStyles();
  if (tab === "publicacao") loadAccounts();
}

$(".abas").addEventListener("click", (ev) => {
  const b = ev.target.closest("[role=tab]");
  if (b) selectTab(b.dataset.aba);
});
$(".abas").addEventListener("keydown", (ev) => {
  const i = TABS.indexOf(app.tab);
  const next = { ArrowRight: i + 1, ArrowLeft: i - 1, Home: 0, End: TABS.length - 1 }[ev.key];
  if (next === undefined) return;
  ev.preventDefault();
  selectTab(TABS[(next + TABS.length) % TABS.length], { focus: true });
});
window.addEventListener("hashchange", () => selectTab(location.hash.slice(1)));

// ---- pausas ---------------------------------------------------------------------------

const hasPause = (ch, stage) => app.state.pausas.some((p) => p.channel === ch && p.stage === stage);

function stagePaused(stage) {
  const paused = app.state.etapas_pausadas[stage] || [];
  const scope = scopeChannels();
  return scope.length > 0 && scope.every((c) => paused.includes(c));
}

function paintPauses() {
  const all = hasPause(null, null);
  const top = $("#pausar-tudo");
  top.textContent = all ? "Retomar tudo" : "Pausar tudo";
  top.classList.toggle("ativo", all);
  for (const b of $$(".pausa-etapa")) {
    const stage = b.dataset.stage;
    const on = hasPause(channel(), stage);
    b.textContent = `${on ? "Retomar" : "Pausar"} ${STAGE[stage]}`;
    b.classList.toggle("ativo", on);
    const paused = stagePaused(stage);
    $(`[data-info="${stage}"]`).hidden = !paused;
    $(`#aba-${stage}`).classList.toggle("pausada", paused);
  }
}

async function togglePause(ch, stage) {
  try {
    await post(hasPause(ch, stage) ? "/api/resume" : "/api/pause", { channel: ch, stage });
  } catch (e) { toast(e.message, "erro"); }
  await loadState();
}

$("#pausar-tudo").addEventListener("click", () => togglePause(null, null));
for (const b of $$(".pausa-etapa")) b.addEventListener("click", () => togglePause(channel(), b.dataset.stage));

// ---- topo -----------------------------------------------------------------------------

$("#canal").addEventListener("change", () => {
  store.set("canal", channel() || "");
  for (const t of TABS) resetList(t);
  paintPauses();
  renderPacks();
  renderSidebarState();
  loadList(app.tab);
  if (app.tab === "captacao") loadSources();
});

$("#buscar").addEventListener("click", async (ev) => {
  const b = ev.currentTarget;
  b.disabled = true;
  b.textContent = "Buscando…";
  let total = 0;
  try {
    for (const id of scopeChannels()) total += (await post(`/api/capture-now?${q({ channel: id })}`)).novos;
    toast(total ? `${total} vídeo(s) novo(s) na captação` : "Nenhum vídeo novo nas fontes");
  } catch (e) {
    toast(e.message, "erro");
  } finally {
    b.disabled = false;
    b.textContent = "Buscar agora";
  }
});

// ---- listas de prévias -----------------------------------------------------------------

const lists = Object.fromEntries(TABS.map((t) => [t, {
  grid: $(`.grade[data-lista="${t}"]`), more: $(`[data-mais="${t}"]`), empty: $(`[data-vazio="${t}"]`),
  cards: new Map(), done: false, loading: false, again: false, stale: true,
}]));

function resetList(tab) {
  const L = lists[tab];
  for (const el of L.cards.values()) dropCard(el);
  L.cards.clear();
  L.done = false;
  L.stale = true;
}

async function loadList(tab, { more = false } = {}) {
  const L = lists[tab];
  if (L.loading) { L.again = !more || L.again; return; }
  L.loading = true;
  try {
    const params = { aba: tab };
    if (channel()) params.channel = channel();
    // a fila da Publicação vem inteira na primeira página; o limite e as páginas seguintes contam só o resto
    const paged = [...L.cards.entries()].filter(([, el]) => !queued(tab, el._c)).map(([id]) => id);
    let limit = Math.min(100, Math.max(PAGE, paged.length));
    if (more && paged.length) {
      params.before_id = Math.min(...paged);
      limit = PAGE;
    }
    params.limit = limit;
    const items = await api(`/api/videos?${q(params)}`);
    if (!more) {  // um card que saiu da aba (ex.: descartado) some na atualização
      const seen = new Set(items.map((c) => c.id));
      for (const [id, el] of L.cards) if (!seen.has(id)) { dropCard(el); L.cards.delete(id); }
    }
    L.done = items.filter((c) => !queued(tab, c)).length < limit;
    for (const c of items) {
      let el = L.cards.get(c.id);
      if (!el) { el = createCard(tab); L.cards.set(c.id, el); }
      showCard(el, c);
    }
    place(tab);
    L.stale = false;
  } catch (e) {
    toast(`painel: ${e.message}`, "erro");
  } finally {
    L.loading = false;
    if (L.again) { L.again = false; loadList(tab); }
  }
}

// na Publicação, os vídeos editados são a fila: vêm antes, na ordem em que saem; o resto, do mais novo ao mais velho
const queued = (tab, c) => tab === "publicacao" && c?.estado === "editado";

function order(tab, [id, el]) {
  return queued(tab, el._c) ? [0, el._c.fila ?? Infinity, -id] : [1, 0, -id];
}

function place(tab) {
  const L = lists[tab];
  const before = (a, b) => { const x = order(tab, a), y = order(tab, b); return x[0] - y[0] || x[1] - y[1] || x[2] - y[2]; };
  [...L.cards.entries()].sort(before).forEach(([, el], i) => {
    if (L.grid.children[i] !== el) L.grid.insertBefore(el, L.grid.children[i] || null);
  });
  L.empty.hidden = L.cards.size > 0;
  L.more.hidden = L.done || L.cards.size === 0;
}

for (const t of TABS) lists[t].more.addEventListener("click", () => loadList(t, { more: true }));

let listTimer = null;
function refreshListsSoon() {
  clearTimeout(listTimer);
  listTimer = setTimeout(() => {
    for (const t of TABS) lists[t].stale = true;
    loadList(app.tab);
  }, 300);
}

let stateTimer = null;
function refreshStateSoon() {
  clearTimeout(stateTimer);
  stateTimer = setTimeout(loadState, 800);
}

function repaintCards() {
  for (const L of Object.values(lists)) for (const el of L.cards.values()) if (el._c) showCard(el, el._c);
}

function showCard(el, c) {  // cada card no seu try: um vídeo com um dado estranho não apaga a lista inteira
  try {
    updateCard(el, c);
  } catch (e) {
    console.error(e);
    el._key = null;  // a próxima atualização tenta de novo
    put(el._refs.info, h("p", { class: "erro-msg", text: `não deu para mostrar este vídeo: ${e.message}` }));
  }
}

function setProgress(id, pct) {
  for (const L of Object.values(lists)) {
    const el = L.cards.get(id);
    if (el && el._c.status === "andamento") el._refs.fill.style.width = `${pct}%`;
  }
}

// ---- card e prévia 9:16 ----------------------------------------------------------------

const watcher = new IntersectionObserver((entries) => {
  for (const e of entries) {
    if (e.isIntersecting) e.target.play().catch(() => {});
    else e.target.pause();
  }
}, { threshold: 0.2 });

function releaseVideos(root) {
  for (const v of root.querySelectorAll("video")) {
    watcher.unobserve(v);
    v.pause();
    v.removeAttribute("src");
    v.load();
  }
}

function dropCard(el) {
  releaseVideos(el);
  el.remove();
}

function createCard(tab) {
  const media = h("div", { class: "midia" });
  const selo = h("span", { class: "selo" });
  const tag = h("span", { class: "tag" });
  const fill = h("div", { class: "preenchido" });
  const frame = h("div", { class: "tela", tabindex: "0", role: "button" },
                  media, selo, tag, h("div", { class: "progresso" }, fill));
  const info = h("div", { class: "info" });
  const el = h("article", { class: "card" }, frame, info);
  el._tab = tab;
  el._refs = { frame, media, selo, tag, fill, info };
  // a atualização que esperou uma lista de escolha fechar entra quando o foco sai do card
  info.addEventListener("focusout", (ev) => {
    if (!info.contains(ev.relatedTarget)) setTimeout(() => { if (el._c && el.isConnected) showCard(el, el._c); });
  });
  const open = () => openDetail(el._c.id);
  frame.addEventListener("click", open);
  frame.addEventListener("keydown", (ev) => {
    if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); open(); }
  });
  return el;
}

const headline = (c) => c.manchete || c.titulo || c.fonte || "sem título";
const finalCover = (c) => !!c.capa && c.capa.split("?")[0].endsWith("/final.jpg");  // arquivado: só a capa final

function previewKey(c) {
  if (c.video) return c.video;
  if (finalCover(c)) return c.capa;
  const base = channelInfo(c.canal)?.texto_base || "";
  return JSON.stringify([styleOf(c.estilo)?.tipo || "", headline(c), c.autor, c.local, c.capa, base]);
}

function updateCard(el, c) {
  el._c = c;
  el.className = `card s-${c.status}`;
  el.dataset.id = c.id;
  const r = el._refs;
  r.frame.setAttribute("aria-label", `Abrir os detalhes: ${headline(c)}`);
  const preview = previewKey(c);
  if (el._preview !== preview) {  // refeita só quando muda: os vídeos não recomeçam a cada atualização
    el._preview = preview;
    renderPreview(r.media, c);
  }
  r.selo.textContent = SELO[c.estado] || c.estado;
  r.selo.title = ESTADO[c.estado] || c.estado;
  r.tag.textContent = c.video || finalCover(c) ? "final" : "prévia";
  r.fill.style.width = `${c.progresso}%`;
  const key = JSON.stringify([c, app.version, app.state.canais.length]);
  if (el._key !== key && !busy(r.info)) {
    el._key = key;
    const typed = draft(r.info);
    renderInfo(r.info, c, el._tab);
    if (typed) keepDraft(r.info, typed, c);
  }
}

function busy(info) {  // não refaz os controles com uma lista de escolha aberta: ela fecharia na mão de quem escolhe
  const active = document.activeElement;
  return info.contains(active) && active.matches("select");
}

// o servidor junta os espaços ao salvar: "a  b " é o mesmo texto que "a b"
const words = (text) => (text || "").split(/\s+/).filter(Boolean).join(" ");
const sameText = (a, b) => words(a) === words(b);

function draft(info) {  // o texto da faixa digitado e não salvo, e o cursor: passam para os controles refeitos
  const input = $("input.texto", info);
  if (!input) return null;
  const focused = document.activeElement === input;
  const dirty = input.classList.contains("sujo");
  if (!focused && !dirty) return null;
  return { value: dirty ? input.value : null, focused, start: input.selectionStart, end: input.selectionEnd };
}

function keepDraft(info, typed, c) {
  const input = $("input.texto", info);
  if (!input) return;
  if (typed.value !== null) {  // sem nada digitado, vale o texto salvo, que pode ter mudado
    input.value = typed.value;
    input.classList.toggle("sujo", !sameText(typed.value, c.manchete));
  }
  if (typed.focused && !input.disabled) {
    input.focus();
    input.setSelectionRange(typed.start, typed.end);
  }
}

function renderPreview(box, c) {
  releaseVideos(box);
  if (c.video) {
    put(box, h("video", { class: "final", loop: true, playsinline: true, preload: "metadata", muted: true,
                          src: c.video, poster: c.capa, hidden: true }));
  } else if (finalCover(c)) {
    put(box, h("img", { class: "final", src: c.capa, alt: "", loading: "lazy" }));
  } else {
    put(box, montage(c));
  }
  for (const v of box.querySelectorAll("video")) {
    v.muted = true;
    v.hidden = false;  // antes do observe: um vídeo escondido nunca entra na tela
    watcher.observe(v);
  }
}

function sourceMedia(c, cls = "") {
  if (c.local) return h("video", { class: cls, loop: true, playsinline: true, preload: "metadata", muted: true,
                                   src: c.local, poster: c.capa, hidden: true });
  if (c.capa) return h("img", { class: cls, src: c.capa, alt: "", loading: "lazy" });
  return h("div", { class: "sem-imagem", text: "sem imagem" });
}

function blurred(c) {
  return c.capa ? h("img", { class: "borrao", src: c.capa, alt: "", loading: "lazy" }) : null;
}

function bar(text, credit) {
  return h("div", { class: "faixa" }, h("p", { text }), credit ? h("span", { class: "credito", text: credit }) : null);
}

function montage(c) {
  const style = styleOf(c.estilo);
  const tipo = style?.tipo || "faixa_cima";
  const text = headline(c);
  const credit = c.autor || "";
  const m = h("div", { class: `montagem m-${tipo}` });
  if (tipo === "faixa_dupla") {
    m.append(bar(text), h("div", { class: "meio" }, sourceMedia(c)),
             h("div", { class: "faixa-baixo" }, h("p", { text: channelInfo(c.canal)?.texto_base || "" }),
               credit ? h("span", { class: "credito", text: credit }) : null));
  } else if (tipo === "comentario") {
    m.append(h("div", { class: "fundo" }, blurred(c)),
             h("div", { class: "cartao" },
               h("div", { class: "cartao-topo" }, h("span", { class: "avatar" }),
                 h("span", { text: credit || "@autor" })),
               h("p", { class: "cartao-texto", text }),
               h("div", { class: "cartao-midia" }, sourceMedia(c))));
  } else if (tipo === "borrado") {
    m.append(h("div", { class: "fundo" }, blurred(c)), h("div", { class: "centro" }, sourceMedia(c)),
             h("p", { class: "texto-contorno", text }));
  } else if (tipo === "karaoke") {
    m.append(h("div", { class: "cheio" }, sourceMedia(c)), bar(text, credit),
             h("p", { class: "legenda" }, "a ", h("b", { text: "legenda" }), " sai aqui"));
  } else if (tipo === "meme") {
    m.append(bar(text, credit),
             h("div", { class: "meme-capa" }, c.capa ? h("img", { src: c.capa, alt: "", loading: "lazy" })
                                                     : sourceMedia(c)),
             h("div", { class: "meme-clipe" }, h("span", { text: `clipe: ${style.rotulo}` })));
  } else {
    m.append(bar(text, credit), h("div", { class: "meio" }, sourceMedia(c)));
  }
  return m;
}

const canRedo = (c) => !!c.estilo && (["editado", "revisar"].includes(c.estado)
                                      || (c.estado === "erro" && c.fila_erro === "pronto"));
const canDiscard = (c) => !LOCKED.includes(c.estado);

function renderInfo(info, c, tab) {
  const source = tab === "captacao" && c.fonte !== c.autor ? c.fonte : null;  // um perfil é o próprio autor
  const meta = [c.autor, source, fmtDuration(c.duracao)].filter(Boolean).join(" · ");
  const title = tab === "edicao" ? (c.titulo || c.fonte) : (tab === "publicacao" ? headline(c) : (c.titulo || c.fonte));
  put(info,
    h("div", { class: "linha1" }, h("span", { class: "canal", text: channelName(c.canal) }),
      h("span", { class: "nota", title: "Nota da captação", text: `nota ${fmtNumber(c.nota)}` })),
    h("p", { class: "titulo", title: title || "", text: title || "sem título" }),
    h("p", { class: "meta" }, meta ? h("span", { text: meta }) : null,
      h("span", { class: `chip ${c.autorizada ? "ok" : "alerta"}`, text: c.autorizada ? "autorizado" : "sem permissão" })),
    c.erro ? h("p", { class: "erro-msg", text: c.erro }) : null,
    c.status === "erro" ? h("button", { type: "button", class: "tentar", onclick: (ev) =>
      act(ev.currentTarget, `/api/videos/${c.id}/retry`, null, "Vai tentar de novo") }, "Tentar de novo") : null,
    tab === "edicao" ? editControls(c) : null,
    tab === "publicacao" ? publishControls(c) : null,
  );
}

async function act(button, path, body, done) {
  if (button) button.disabled = true;
  try {
    await post(path, body);
    if (done) toast(done);
    refreshListsSoon();
    refreshStateSoon();
    return true;
  } catch (e) {
    toast(e.message, "erro");
    return false;
  } finally {
    if (button) button.disabled = false;
  }
}

function discard(c, button) {
  if (!confirm("Descartar este vídeo? Os arquivos dele no computador e no Drive são apagados e ele não volta mais.")) {
    return Promise.resolve(false);
  }
  return act(button, `/api/videos/${c.id}/discard`, null, "Vídeo descartado");
}

function editControls(c) {
  const locked = LOCKED.includes(c.estado);
  const select = h("select", { class: "estilo", "aria-label": "Estilo", disabled: locked });
  if (!c.estilo) select.append(h("option", { value: "", text: "Estilo automático" }));
  for (const s of app.styles) {
    select.append(h("option", { value: s.nome, disabled: !s.disponivel, title: s.motivo || null,
                                text: s.disponivel ? s.rotulo : `${s.rotulo} (indisponível)` }));
  }
  select.value = c.estilo || "";
  select.addEventListener("change", async () => {
    if (!select.value) return;
    const ok = await act(select, `/api/videos/${c.id}/style`, { estilo: select.value }, "Estilo trocado");
    if (!ok) select.value = c.estilo || "";
    select.blur();
  });
  const input = h("input", { class: "texto", type: "text", maxlength: "120", value: c.manchete || "",
                             placeholder: "Texto da faixa (automático)", "aria-label": "Texto da faixa",
                             disabled: locked });
  input.addEventListener("input", () => input.classList.toggle("sujo", !sameText(input.value, c.manchete)));
  const form = h("form", { class: "texto-form" }, input, h("button", { type: "submit", disabled: locked }, "Salvar"));
  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    if (await act(ev.submitter, `/api/videos/${c.id}/text`, { manchete: input.value }, "Texto salvo")) {
      input.classList.remove("sujo");
      input.blur();
    }
  });
  return h("div", { class: "controles-card" }, select, form,
    h("div", { class: "botoes" },
      canRedo(c) ? h("button", { type: "button", title: "Refaz o vídeo com o estilo e o texto atuais",
        onclick: (ev) => redo(c, input, ev.currentTarget) }, "Refazer") : null,
      c.estado === "revisar" ? h("button", { type: "button", class: "primario",
        onclick: (ev) => act(ev.currentTarget, `/api/videos/${c.id}/approve`, null, "Aprovado") }, "Aprovar") : null,
      canDiscard(c) ? h("button", { type: "button", class: "perigo",
        onclick: (ev) => discard(c, ev.currentTarget) }, "Descartar") : null));
}

async function redo(c, input, button) {  // o texto digitado e ainda não salvo entra no vídeo refeito
  if (!input.classList.contains("sujo")) {
    return act(button, `/api/videos/${c.id}/style`, { estilo: c.estilo }, "Vai ser refeito");
  }
  // nos estados em que o Refazer aparece, salvar o texto já manda refazer: uma chamada só
  const ok = await act(button, `/api/videos/${c.id}/text`, { manchete: input.value }, "Texto salvo; o vídeo vai ser refeito");
  if (ok) {
    input.classList.remove("sujo");
    input.blur();
  }
  return ok;
}

function turn(c) {  // quando o vídeo da fila sai, na conta do trabalhador da publicação, ou por que ele espera
  return c.espera ? h("p", { class: "horario espera" }, "Sem horário: ", h("strong", { text: c.espera }))
    : h("p", { class: "horario" }, "Próximo horário: ", h("strong", { text: fmtSlot(c.proximo_horario) }));
}

function publishControls(c) {
  const fixed = SENT.includes(c.estado);
  const grid = h("div", { class: "destinos" });
  for (const p of PLATFORMS) {
    const current = c.destinos.find((d) => d.plataforma === p)?.conta || "";
    const select = h("select", { "data-rede": p, "aria-label": `Conta do ${NET[p]}`, disabled: fixed });
    select.append(h("option", { value: "", text: "não publicar" }));
    const known = (app.accounts[p] || []).map((a) => a.conta);
    if (current && !known.includes(current)) known.push(current);
    for (const a of known) select.append(h("option", { value: a, text: a }));
    select.value = current;
    select.addEventListener("change", async () => {
      const destinos = $$("select", grid).filter((s) => s.value)
        .map((s) => ({ plataforma: s.dataset.rede, conta: s.value }));
      if (!await act(select, `/api/videos/${c.id}/destinations`, { destinos }, "Destinos salvos")) {
        select.value = current;
      }
      select.blur();
    });
    grid.append(h("label", { class: "destino" }, h("span", { class: "rede", text: NET[p] }), select));
  }
  return h("div", { class: "controles-card" },
    c.estado === "editado" ? turn(c) : null,
    grid,
    c.estado === "editado" ? h("button", { type: "button", class: "primario", onclick: (ev) => publishNow(c, ev) },
                               "Publicar agora") : null,
    c.publicacoes.length ? publications(c.publicacoes) : null);
}

async function publishNow(c, ev) {
  const b = ev.currentTarget;
  b.textContent = "Publicando…";
  const ok = await act(b, `/api/videos/${c.id}/publish-now`, null, "Publicação concluída");
  if (ok) return;
  b.textContent = "Publicar agora";
  refreshListsSoon();  // 409 e 502 também mudam o vídeo: o aviso diz o que saiu, o que espera ou o erro
  refreshStateSoon();
}

function publications(pubs) {
  return h("ul", { class: "publicacoes" }, pubs.map((p) => h("li", {},
    h("span", { class: `chip st-${p.status}`, title: p.motivo || null, text: `${NET[p.plataforma] || p.plataforma} · ${p.status}` }),
    pubLink(p),
    p.legenda ? h("button", { type: "button", class: "mini", onclick: () => copy(p.legenda, "Legenda copiada") },
                  "Copiar legenda") : null)));
}

function pubLink(p) {
  if (!p.url) return p.status === "rascunho" ? h("span", { class: "suave", text: "na caixa de entrada do app" }) : null;
  if (/^https?:\/\//.test(p.url)) return h("a", { href: p.url, target: "_blank", rel: "noopener" }, "abrir");
  if (p.url.startsWith("file://")) {
    return h("span", { class: "suave", title: filePath(p.url), text: "cópia do ensaio" });
  }
  return null;
}

function filePath(url) {  // file:///… vem codificado (Canal%20Dark); os gravados antes vinham crus, com % ou espaço
  const raw = url.slice(7);
  try { return decodeURIComponent(raw); } catch { return raw; }
}

// ---- detalhe --------------------------------------------------------------------------

function field(dl, label, value) {
  if (value === null || value === undefined || value === "") return;
  dl.append(h("dt", { text: label }), h("dd", {}, value));
}

async function openDetail(id) {
  let v;
  try { v = await api(`/api/videos/${id}`); } catch (e) { toast(e.message, "erro"); return; }
  const src = v.video || v.local;
  const media = src ? h("video", { src, controls: true, playsinline: true, preload: "metadata" })
                    : (v.capa ? h("img", { src: v.capa, alt: "" }) : h("div", { class: "sem-imagem", text: "sem vídeo no computador" }));
  const dl = h("dl");
  field(dl, "Canal", channelName(v.canal));
  field(dl, "Estado", ESTADO[v.estado] || v.estado);
  field(dl, "Título original", v.titulo_origem);
  field(dl, "Texto da faixa", v.manchete);
  field(dl, "Origem", h("a", { href: v.url_origem, target: "_blank", rel: "noopener", text: v.url_origem }));
  field(dl, "Autor", v.autor);
  field(dl, "Fonte", `${v.fonte || "—"} · ${v.fonte_autorizada ? "autorizado" : "sem permissão"}`);
  field(dl, "Tom", v.tom === "meme" ? "meme" : "sério");
  field(dl, "Nota", fmtNumber(v.nota));
  field(dl, "Duração", fmtDuration(v.duracao));
  field(dl, "Estilo", styleOf(v.estilo)?.rotulo || v.estilo);
  field(dl, "Pacote", v.pacote);
  field(dl, "Destinos", v.destinos.map((d) => `${NET[d.plataforma]}: ${d.conta}`).join(", ") || "nenhuma rede");
  if (v.estado === "editado") field(dl, "Próximo horário", v.espera ? `sem horário: ${v.espera}` : fmtSlot(v.proximo_horario));
  field(dl, "Erro", v.erro);
  const buttons = h("div", { class: "botoes" });
  const after = async (ok) => { if (ok) $("#detalhe").close(); };
  if (v.estado === "erro") buttons.append(h("button", { type: "button", onclick: async (ev) =>
    after(await act(ev.currentTarget, `/api/videos/${id}/retry`, null, "Vai tentar de novo")) }, "Tentar de novo"));
  if (v.estado === "revisar") buttons.append(h("button", { type: "button", class: "primario", onclick: async (ev) =>
    after(await act(ev.currentTarget, `/api/videos/${id}/approve`, null, "Aprovado")) }, "Aprovar"));
  if (v.estado === "editado") buttons.append(h("button", { type: "button", class: "primario", onclick: async (ev) => {
    if (!await act(ev.currentTarget, `/api/videos/${id}/publish-now`, null, "Publicação concluída")) {
      refreshListsSoon();  // 409 e 502 também mudam o vídeo: o aviso diz o que saiu, o que espera ou o erro
      refreshStateSoon();
    }
    $("#detalhe").close();  // o que está aberto ficou velho; o cartão mostra o vídeo como ficou
  } }, "Publicar agora"));
  if (canDiscard(v)) buttons.append(h("button", { type: "button", class: "perigo", onclick: async (ev) =>
    after(await discard(v, ev.currentTarget)) }, "Descartar"));
  put($("#detalhe-corpo"), h("div", { class: "detalhe" },
    h("div", { class: "detalhe-midia" }, media),
    h("div", { class: "detalhe-dados" }, h("h2", { id: "detalhe-titulo", text: headline(v) }), dl,
      v.publicacoes.length ? h("h3", { text: "Publicações" }) : null,
      v.publicacoes.length ? publications(v.publicacoes) : null, buttons)));
  $("#detalhe").showModal();
}

$("#detalhe").addEventListener("close", () => releaseVideos($("#detalhe-corpo")));
$("#detalhe").addEventListener("click", (ev) => { if (ev.target === ev.currentTarget) ev.currentTarget.close(); });

// ---- captação: fontes, tendências, Drive ---------------------------------------------------

const groupOpen = new Map();  // canal → grupo de fontes aberto ou fechado pelo usuário

async function loadSources() {
  const ids = scopeChannels();
  if (!ids.length) return;
  let sources;
  try {
    sources = await Promise.all(ids.map((id) => api(`/api/sources?${q({ channel: id })}`)));
  } catch (e) { toast(e.message, "erro"); return; }
  put($("#fontes"), ids.map((id, i) => {
    const items = h("ul", { class: "lista-fontes" }, sources[i].map((s) => sourceItem(id, s)));
    if (!sources[i].length) items.append(h("li", { class: "suave", text: "Nenhuma fonte ainda." }));
    if (ids.length === 1) return items;
    const group = h("details", { class: "grupo", open: groupOpen.has(id) ? groupOpen.get(id) : !narrow() },
                    h("summary", { text: `${channelName(id)} (${sources[i].length})` }), items);
    group.addEventListener("toggle", () => groupOpen.set(id, group.open));
    return group;
  }));
  const form = $("#nova-fonte");
  $("#nova-canal").hidden = ids.length === 1;
  const pick = form.elements.channel;
  if (pick.options.length !== app.state.canais.length) {
    pick.replaceChildren(...app.state.canais.map((c) => new Option(c.nome, c.id)));
  }
}

async function changeSource(path, method, body, done) {
  try {
    await send(method, path, body);
    toast(done);
  } catch (e) { toast(e.message, "erro"); }
  loadSources();
}

function sourceItem(ch, s) {
  const label = URL_SOURCES.includes(s.tipo) && s.url
    ? h("a", { class: "fonte-rotulo", href: s.url, target: "_blank", rel: "noopener", text: s.rotulo })
    : h("span", { class: "fonte-rotulo", text: s.rotulo });
  const move = h("select", { class: "mover", "aria-label": `Mover ${s.rotulo} para outro canal` },
    h("option", { value: "", text: "mover para…" }),
    app.state.canais.filter((c) => c.id !== ch).map((c) => h("option", { value: c.id, text: c.nome })));
  move.addEventListener("change", () => {
    if (move.value) changeSource("/api/sources", "PATCH", { channel: ch, index: s.index, mover_para: move.value },
                                 `Fonte movida para ${channelName(move.value)}`);
  });
  const other = s.tom === "meme" ? "serio" : "meme";
  const kind = [SOURCE_KIND[s.tipo], s.so_creative_commons ? "só Creative Commons" : ""].filter(Boolean).join(" · ");
  return h("li", { class: "fonte" },
    h("div", { class: "fonte-topo" }, label,
      kind ? h("span", { class: "fonte-tipo", text: kind }) : null),
    h("div", { class: "fonte-acoes" },
      h("button", { type: "button", class: `chip tom-${s.tom}`, title: `Tom ${s.tom === "meme" ? "meme" : "sério"}: clique para trocar`,
        onclick: () => changeSource("/api/sources", "PATCH", { channel: ch, index: s.index, tom: other }, "Tom trocado") },
        s.tom === "meme" ? "meme" : "sério"),
      h("button", { type: "button", role: "switch", "aria-checked": s.autorizado ? "true" : "false",
        class: `interruptor ${s.autorizado ? "ligado" : ""}`,
        title: s.autorizado ? "O autor autorizou o uso" : "Sem permissão escrita do autor (com crédito)",
        onclick: () => changeSource("/api/sources", "PATCH", { channel: ch, index: s.index, autorizado: !s.autorizado },
                                    s.autorizado ? "Marcada como sem permissão" : "Marcada como autorizada") },
        h("span", { class: "bolinha" }), s.autorizado ? "autorizado" : "sem permissão"),
      move,
      h("button", { type: "button", class: "remover", "aria-label": `Remover ${s.rotulo}`, title: "Remover fonte",
        onclick: () => {
          if (confirm(`Remover a fonte ${s.rotulo}?`)) {
            changeSource(`/api/sources?${q({ channel: ch, index: s.index })}`, "DELETE", null, "Fonte removida");
          }
        } }, "✕")));
}

function syncSourceForm() {
  const form = $("#nova-fonte");
  const tipo = form.elements.tipo.value;
  const isUrl = URL_SOURCES.includes(tipo);
  $("#valor-rotulo").textContent = isUrl ? "Link" : "Busca";
  form.elements.valor.placeholder = {
    youtube_canal: "https://www.youtube.com/@canal", tiktok_perfil: "https://www.tiktok.com/@perfil",
    instagram_perfil: "https://www.instagram.com/perfil/", youtube_busca: "ex.: meme gta 6",
    pexels: "ex.: cute cat", pixabay: "ex.: kitten",
  }[tipo];
  form.elements.valor.type = isUrl ? "url" : "text";
  $("#so-cc").hidden = tipo !== "youtube_busca";
}

$("#nova-fonte").elements.tipo.addEventListener("change", syncSourceForm);
$("#nova-fonte").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const form = ev.currentTarget;
  const tipo = form.elements.tipo.value;
  const ch = channel() || form.elements.channel.value;
  const value = form.elements.valor.value.trim();
  const body = { channel: ch, tipo, tom: form.elements.tom.value, autorizado: form.elements.autorizado.checked,
                 so_creative_commons: tipo === "youtube_busca" && form.elements.so_creative_commons.checked };
  body[URL_SOURCES.includes(tipo) ? "url" : "busca"] = value;
  const button = ev.submitter || $("[type=submit]", form);
  button.disabled = true;
  try {
    await post("/api/sources", body);
    toast(`Fonte adicionada em ${channelName(ch)}`);
    form.elements.valor.value = "";
    form.elements.autorizado.checked = false;
    loadSources();
  } catch (e) {
    toast(e.message, "erro");
  } finally {
    button.disabled = false;
  }
});

function renderSidebarState() {
  const trends = $("#tendencias");
  const terms = (app.state.tendencias || []).slice(0, 16);
  put(trends, terms.map((t) => h("li", {}, h("button", { type: "button", class: "chip termo",
    title: "Usar como busca no YouTube", onclick: () => {
      const form = $("#nova-fonte");
      form.elements.tipo.value = "youtube_busca";
      syncSourceForm();
      form.elements.valor.value = t;
      form.elements.valor.focus();
    } }, t))));
  if (!terms.length) trends.append(h("li", { class: "suave", text: "A lista aparece depois da primeira busca." }));

  const d = app.state.drive || {};
  const drive = $("#drive");
  if (!d.uso) {
    put(drive, h("p", { class: "suave", text: "Não consegui ler o uso do Drive agora." }));
  } else if (d.uso.total) {
    const pct = Math.round(d.uso.fracao * 100);
    const full = d.uso.fracao >= d.limite;
    put(drive,
      h("div", { class: `medidor ${full ? "lotado" : ""}`, role: "meter", "aria-valuemin": "0", "aria-valuemax": "100",
                 "aria-valuenow": String(pct), "aria-label": "Uso do Drive" },
        h("div", { class: "medidor-uso", style: `width: ${Math.min(100, pct)}%` })),
      h("p", { text: `${fmtBytes(d.uso.usado)} de ${fmtBytes(d.uso.total)} (${pct}%)` }),
      full ? h("p", { class: "erro-msg", text: `Acima de ${Math.round(d.limite * 100)}%: a captação fica pausada até liberar espaço.` }) : null);
  } else {
    put(drive, h("p", { text: `Pasta local: ${fmtBytes(d.uso.usado)} usados` }));
  }

  const stock = $("#estoque");
  put(stock, scopeChannels().map((id) => {
    const s = app.state.estoque?.[id];
    if (!s) return null;
    const pct = s.max ? Math.min(100, Math.round((100 * s.atual) / s.max)) : 0;
    return h("div", { class: "estoque-linha" },
      h("div", { class: "estoque-topo" }, h("span", { text: channelName(id) }),
        h("span", { class: "suave", text: `${s.atual} de ${s.max} no estoque` })),
      h("div", { class: `medidor fino ${s.atual >= s.max ? "lotado" : ""}` },
        h("div", { class: "medidor-uso", style: `width: ${pct}%` })));
  }));
}

// ---- edição: pacotes ------------------------------------------------------------------

function renderPacks() {
  put($("#pacotes"), scopeChannels().map((id) => {
    const p = app.state.pacotes?.[id];
    if (!p) return h("div", { class: "pacote sem-pacote" }, h("strong", { text: channelName(id) }),
                     h("span", { text: "nenhum pacote ainda" }));
    const pct = p.total ? Math.round((100 * p.feitos) / p.total) : 0;
    return h("div", { class: "pacote" }, h("strong", { text: channelName(id) }),
      h("span", { text: `Pacote ${p.numero} · ${p.feitos} de ${p.total} editados` }),
      h("div", { class: "medidor fino" }, h("div", { class: "medidor-uso", style: `width: ${pct}%` })));
  }));
}

// ---- publicação: contas ---------------------------------------------------------------

function renderAccounts() {
  const rows = [];
  for (const p of PLATFORMS) {
    for (const a of app.accounts[p] || []) {
      rows.push(h("tr", {},
        h("td", { "data-rotulo": "Rede", text: NET[p] }),
        h("td", { "data-rotulo": "Conta", text: a.conta }),
        h("td", { "data-rotulo": "Situação" }, h("span", { class: `chip conta-${a.status}`, text: ACCOUNT[a.status] || a.status })),
        h("td", { "data-rotulo": "Para conectar", class: a.status === "conectada" ? "cmd vazia" : "cmd" },
          a.status === "conectada" ? h("span", { class: "suave", text: "—" })
            : h("div", { class: "comando" }, h("code", { text: a.comando }),
                h("button", { type: "button", class: "mini", onclick: () => copy(a.comando, "Comando copiado") }, "Copiar"),
                a.status === "expirada" ? h("button", { type: "button", class: "mini primario",
                  onclick: (ev) => retryAccount(p, a.conta, ev.currentTarget) }, "Tentar de novo") : null))));
    }
  }
  put($("#contas"), rows.length
    ? h("table", { class: "tabela-contas" },
        h("thead", {}, h("tr", {}, ["Rede", "Conta", "Situação", "Para conectar"].map((t) => h("th", { text: t })))),
        h("tbody", {}, rows))
    : h("p", { class: "suave", text: "Nenhuma conta em contas: nos canais." }));
  $("#contas-nota").textContent = app.state.ensaio
    ? "Modo ensaio: nada é publicado de verdade; os vídeos vão para dados/ensaio. Rode os comandos no Terminal, na pasta do Canal Dark, para conectar cada conta."
    : "Rode os comandos no Terminal, na pasta do Canal Dark. Troque … pelos dados da conta (veja docs/contas.md).";
}

async function retryAccount(platform, account, button) {  // depois do `canaldark auth`: solta só esta conta
  button.disabled = true;
  try {
    const r = await post(`/api/accounts/${encodeURIComponent(platform)}/${encodeURIComponent(account)}/retry`);
    if (r.status === "falta") toast(`${NET[platform]} (${account}): ainda falta conectar; rode o comando`, "erro");
    else toast(`${NET[platform]} (${account}): a conta volta a ser tentada`);
    refreshListsSoon();
    await loadAccounts();
  } catch (e) {
    toast(e.message, "erro");
  } finally {
    button.disabled = false;
  }
}

// ---- log ------------------------------------------------------------------------------

function logLine(d, ts) {
  const ol = $("#log-lista");
  const when = ts ? new Date(ts) : new Date();
  const li = h("li", { class: `nivel-${d.level || "info"}` },
    h("time", { text: when.toLocaleTimeString("pt-BR", { timeZone: TZ }) }),
    `${d.stage ? `[${STAGE[d.stage] || d.stage}] ` : ""}${d.msg}`);
  const atBottom = ol.scrollTop + ol.clientHeight >= ol.scrollHeight - 20;
  ol.append(li);
  while (ol.children.length > 500) ol.firstElementChild.remove();
  if (atBottom) ol.scrollTop = ol.scrollHeight;
  const last = $("#log-ultimo");
  last.textContent = d.msg;
  last.className = `log-ultimo nivel-${d.level || "info"}`;
}

function setLogOpen(open) {
  $("#log-lista").hidden = !open;
  $("#log-alternar").setAttribute("aria-expanded", open ? "true" : "false");
  document.body.classList.toggle("log-aberto", open);
  store.set("log", open ? "1" : "0");
  if (open) $("#log-lista").scrollTop = $("#log-lista").scrollHeight;
}

$("#log-alternar").addEventListener("click", () => setLogOpen($("#log-lista").hidden));

// ---- tempo real -----------------------------------------------------------------------

let retry = 500;
function connect() {
  const ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws`);
  const status = $("#conexao");
  ws.onopen = () => {
    retry = 500;
    status.className = "conexao on";
    status.textContent = "ao vivo";
    $("#log-lista").replaceChildren();
    refreshListsSoon();
    refreshStateSoon();
  };
  ws.onclose = () => {
    status.className = "conexao off";
    status.textContent = "reconectando…";
    setTimeout(connect, retry);
    retry = Math.min(retry * 2, 10000);
  };
  ws.onmessage = (msg) => {
    const ev = JSON.parse(msg.data);
    if (ev.type === "log") {
      logLine(ev.data, ev.ts);
      if (ev.data.stage === "sistema" || ev.data.stage === "captacao") refreshStateSoon();
      if (ev.data.stage === "sistema" && app.tab === "publicacao") loadAccounts();
    } else if (ev.type === "video.progresso") {
      setProgress(ev.data.id, ev.data.pct);
    } else if (ev.type === "video.estado") {
      refreshListsSoon();
      refreshStateSoon();
    }
  };
}

// ---- início ---------------------------------------------------------------------------

async function start() {
  syncSourceForm();
  setLogOpen(store.get("log") === "1");
  await Promise.all([loadState(), loadStyles(), loadAccounts()]);
  const saved = store.get("aba");
  const fromHash = location.hash.slice(1);
  selectTab(TABS.includes(fromHash) ? fromHash : (TABS.includes(saved) ? saved : "captacao"));
  connect();
  setInterval(loadState, 60000);
  setInterval(() => { if (app.tab === "publicacao") loadAccounts(); }, 60000);
}

start();
