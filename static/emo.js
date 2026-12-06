// Эмодзилердин ордуна 3D иконкалар (Microsoft Fluent Emoji 3D, MIT лицензиясы).
// Текстте кездешкен белгилүү эмодзилер <img class="emo"> менен алмаштырылат; жаңы кошулган текст да (MutationObserver).
(function () {
  const M = {"↔": "2194", "⏰": "23f0", "⏱": "23f1", "⏳": "23f3", "☎": "260e", "⚙": "2699", "⚠": "26a0", "⚡": "26a1", "⚪": "26aa", "⛔": "26d4", "✅": "2705", "✈": "2708", "✍": "270d", "✏": "270f", "✨": "2728", "❌": "274c", "❗": "2757", "❤": "2764", "➕": "2795", "⬆": "2b06", "⭐": "2b50", "🌐": "1f310", "🌓": "1f313", "🍽": "1f37d", "🎁": "1f381", "🎉": "1f389", "🎙": "1f399", "🎧": "1f3a7", "🎯": "1f3af", "🎵": "1f3b5", "🏁": "1f3c1", "🏘": "1f3d8", "🏙": "1f3d9", "🏛": "1f3db", "🏠": "1f3e0", "🏢": "1f3e2", "🏥": "1f3e5", "🏪": "1f3ea", "🏫": "1f3eb", "👁": "1f441", "👆": "1f446", "👇": "1f447", "👍": "1f44d", "👎": "1f44e", "👛": "1f45b", "👤": "1f464", "👥": "1f465", "👨": "1f468", "👩": "1f469", "💓": "1f493", "💬": "1f4ac", "💰": "1f4b0", "💳": "1f4b3", "💵": "1f4b5", "💸": "1f4b8", "💼": "1f4bc", "💾": "1f4be", "📄": "1f4c4", "📅": "1f4c5", "📊": "1f4ca", "📋": "1f4cb", "📌": "1f4cc", "📍": "1f4cd", "📏": "1f4cf", "📖": "1f4d6", "📜": "1f4dc", "📝": "1f4dd", "📞": "1f4de", "📡": "1f4e1", "📤": "1f4e4", "📦": "1f4e6", "📱": "1f4f1", "📲": "1f4f2", "📵": "1f4f5", "📷": "1f4f7", "📸": "1f4f8", "🔁": "1f501", "🔄": "1f504", "🔊": "1f50a", "🔍": "1f50d", "🔒": "1f512", "🔔": "1f514", "🔖": "1f516", "🔗": "1f517", "🔢": "1f522", "🔴": "1f534", "🕌": "1f54c", "🕐": "1f550", "🕓": "1f553", "🕘": "1f558", "🕙": "1f559", "🖼": "1f5bc", "🗑": "1f5d1", "🗺": "1f5fa", "😊": "1f60a", "😠": "1f620", "😴": "1f634", "🙋": "1f64b", "🙏": "1f64f", "🚌": "1f68c", "🚐": "1f690", "🚕": "1f695", "🚗": "1f697", "🚘": "1f698", "🚦": "1f6a6", "🚨": "1f6a8", "🚪": "1f6aa", "🚬": "1f6ac", "🛞": "1f6de", "🛠": "1f6e0", "🛡": "1f6e1", "🛣": "1f6e3", "🛰": "1f6f0", "🟠": "1f7e0", "🟡": "1f7e1", "🟢": "1f7e2", "🤖": "1f916", "🤳": "1f933", "🧩": "1f9e9", "🧭": "1f9ed", "🧳": "1f9f3", "🧹": "1f9f9", "🧾": "1f9fe", "🩺": "1fa7a", "🪪": "1faaa", "🫧": "1fae7", "👵": "1f475", "🛒": "1f6d2", "🏋": "1f3cb", "☕": "2615", "🚉": "1f689"};
  const keys = Object.keys(M).sort((a, b) => b.length - a.length);
  const esc = s => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  const RE = new RegExp("(" + keys.map(esc).join("|") + ")\uFE0F?", "gu");
  const SKIP = {SCRIPT:1, STYLE:1, TEXTAREA:1, INPUT:1, SELECT:1, OPTION:1, TITLE:1, NOSCRIPT:1, svg:1, SVG:1, text:1};
  const st = document.createElement("style");
  st.textContent = "html body .sx-chips img{width:26px!important;height:26px!important}html body .sx-cd img{height:48px!important;max-width:58px!important}html body .sx-cd:nth-child(3) img{height:54px!important}html body .drw-l img{width:56px!important;height:56px!important}html body .bnav.pro a:not(.big) img{width:56px!important;height:50px!important}#toast img.emo,.cab-cam img.emo,html.uidark img.emo,html.uidark .yi,html.uidark .bnav.pro a:not(.big) img,html.uidark .drw-l img{filter:invert(1) brightness(1.1)}html body .yi{width:52px!important;height:52px!important;flex:0 0 52px!important}html body .cclist>a.cl .yi,html body .cclist>button.cl .yi,html body .cclist>button .yi{width:50px!important;height:50px!important}img.emo{height:1.75em;width:1.75em;vertical-align:-.45em;margin:0 .04em;display:inline-block;object-fit:contain;pointer-events:none}";
  document.head.appendChild(st);
  function fix(node) {
    const t = node.nodeValue; RE.lastIndex = 0; if (!t || !RE.test(t)) return; RE.lastIndex = 0;
    const p = node.parentNode; if (!p || SKIP[p.nodeName] || (p.closest && p.closest("[contenteditable],svg,.noemo"))) return;
    const f = document.createDocumentFragment(); let last = 0, m;
    while ((m = RE.exec(t))) {
      if (m.index > last) f.appendChild(document.createTextNode(t.slice(last, m.index)));
      const i = document.createElement("img"); i.className = "emo"; i.alt = m[1]; i.draggable = false;
      i.src = "/static/e_" + M[m[1]] + ".webp?v=14"; f.appendChild(i); last = m.index + m[0].length;
    }
    if (last < t.length) f.appendChild(document.createTextNode(t.slice(last)));
    p.replaceChild(f, node);
  }
  function walk(root) {
    if (!root) return;
    if (root.nodeType === 3) return fix(root);
    if (root.nodeType !== 1 || SKIP[root.nodeName]) return;
    const w = document.createTreeWalker(root, NodeFilter.SHOW_TEXT), list = [];
    while (w.nextNode()) list.push(w.currentNode);
    list.forEach(fix);
  }
  const go = () => {
    walk(document.body);
    new MutationObserver(ms => ms.forEach(m => {
      if (m.type === "characterData") fix(m.target); else m.addedNodes.forEach(walk);
    })).observe(document.body, {childList:true, subtree:true, characterData:true});
  };
  document.readyState === "loading" ? document.addEventListener("DOMContentLoaded", go) : go();
})();
