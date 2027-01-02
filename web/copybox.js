// Adds a "Copy" button to every output box (<pre>) on the page, including boxes added later.
// It copies the whole box, also the part scrolled out of view. The platform is served over plain
// http, where browsers block the clipboard API, so it falls back to the older copy command.
(function () {
  const css = `
.cb-wrap{position:relative}
.cb-wrap:has(> pre[hidden]),.cb-wrap:has(> pre:empty){display:contents}
.cb-wrap:has(> pre[hidden]) > .cb-btn,.cb-wrap:has(> pre:empty) > .cb-btn{display:none}
.cb-btn{position:absolute;top:6px;right:8px;z-index:2;font:12px/1 system-ui,sans-serif;padding:5px 9px;
  border:1px solid #0e7075;border-radius:6px;background:#fff;color:#0e7075;cursor:pointer;opacity:.85}
.cb-btn:hover{opacity:1;background:#e8f4f4}
.cb-btn.cb-ok{background:#0e7075;color:#fff}
.cb-btn.cb-bad{border-color:#b3261e;color:#b3261e}`;
  const st = document.createElement('style'); st.textContent = css; document.head.appendChild(st);

  function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) return navigator.clipboard.writeText(text);
    return new Promise((ok, bad) => {
      const ta = document.createElement('textarea');
      ta.value = text; ta.setAttribute('readonly', '');
      ta.style.cssText = 'position:fixed;top:0;left:0;width:1px;height:1px;opacity:0';
      document.body.appendChild(ta); ta.select();
      let done = false; try { done = document.execCommand('copy'); } catch (e) {}
      ta.remove(); done ? ok() : bad(new Error('copy blocked'));
    });
  }

  function add(pre) {
    if (pre.dataset.cb || pre.closest('.cb-wrap')) return;
    pre.dataset.cb = '1';
    const wrap = document.createElement('div'); wrap.className = 'cb-wrap';
    const mt = getComputedStyle(pre).marginTop;        // keep the box where it was
    pre.parentNode.insertBefore(wrap, pre); wrap.appendChild(pre);
    if (mt && mt !== '0px') { wrap.style.marginTop = mt; pre.style.marginTop = '0'; }
    const b = document.createElement('button');
    b.type = 'button'; b.className = 'cb-btn'; b.textContent = 'Copy'; b.title = 'Copy everything in this box';
    b.addEventListener('click', e => {
      e.preventDefault(); e.stopPropagation();
      copyText(pre.textContent).then(
        () => { b.textContent = 'Copied'; b.classList.add('cb-ok'); },
        () => { b.textContent = 'Copy failed'; b.classList.add('cb-bad'); })
        .finally(() => setTimeout(() => { b.textContent = 'Copy'; b.classList.remove('cb-ok', 'cb-bad'); }, 1500));
    });
    wrap.appendChild(b);
  }

  function scan(root) {
    if (root.nodeType !== 1) return;
    if (root.tagName === 'PRE') add(root);
    root.querySelectorAll && root.querySelectorAll('pre').forEach(add);
  }
  function start() {
    scan(document.body);
    new MutationObserver(ms => ms.forEach(m => m.addedNodes.forEach(scan)))
      .observe(document.body, { childList: true, subtree: true });
  }
  document.readyState === 'loading' ? document.addEventListener('DOMContentLoaded', start) : start();
})();
