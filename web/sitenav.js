// The platform menu: one bar of buttons, the same on every page, that stays at the top while the
// page scrolls. The current page is highlighted. A page's own section links (the <nav class="links">
// in its header) move into the bar as a second, smaller row, "On this page".
(function () {
  const PAGES = [
    ['/', 'NX-OS designer'], ['/eos.html', 'Arista designer'], ['/dci.html', 'DCI (NX-OS)'],
    ['/edge.html', 'Edge (NX-OS)'], ['/registry.html', 'Registry'], ['/ops.html', 'Operations'],
    ['/snapshots.html', 'Snapshots'], ['/tests.html', 'Test centre'],
  ];
  const css = `
.sn-bar{position:sticky;top:0;z-index:50;background:var(--bg,#ffe3dc);border-bottom:1px solid var(--line,#e8bfb4);
  box-shadow:0 2px 6px rgba(0,0,0,.06);padding:8px max(4vw,16px)}
.sn-in{max-width:1240px;margin:0 auto;display:flex;flex-direction:column;gap:6px}
.sn-row{display:flex;gap:6px;align-items:center;overflow-x:auto;scrollbar-width:thin;padding-bottom:1px}
.sn-row a{flex:none;text-decoration:none;white-space:nowrap;font-weight:600;border-radius:6px;
  border:1px solid var(--teal,#0d7680);color:var(--teal,#0d7680);background:var(--card,#fff6f3)}
.sn-main a{font-size:14px;padding:6px 12px}
.sn-main a:hover{background:var(--teal,#0d7680);color:#fff}
.sn-main a[aria-current=page]{background:var(--teal,#0d7680);color:#fff;cursor:default}
.sn-sub a{font-size:13px;padding:3px 10px;border-color:var(--line,#e8bfb4);color:var(--ink,#1a1817)}
.sn-sub a:hover{border-color:var(--teal,#0d7680);color:var(--teal,#0d7680)}
.sn-sub a[href^="/"]{display:none}
.sn-sub a[hidden]{display:none}
.sn-lbl{flex:none;font-size:12px;color:var(--soft,#6b5a55);margin-right:2px}
.sn-row a:focus-visible{outline:3px solid var(--teal,#0d7680);outline-offset:2px}`;
  const st = document.createElement('style'); st.textContent = css; document.head.appendChild(st);

  function start() {
    const here = location.pathname.replace(/\/index\.html$/, '/') || '/';
    const bar = document.createElement('nav');
    bar.className = 'sn-bar'; bar.setAttribute('aria-label', 'Platform');
    const inner = document.createElement('div'); inner.className = 'sn-in';
    const main = document.createElement('div'); main.className = 'sn-row sn-main';
    for (const [href, text] of PAGES) {
      const a = document.createElement('a'); a.href = href; a.textContent = text;
      if (href === here) a.setAttribute('aria-current', 'page');
      main.appendChild(a);
    }
    inner.appendChild(main);
    // The page's own section links (#plan, #deploy ...). The elements are moved, not copied, so any
    // script that shows or hides one of them still works.
    const own = document.querySelector('header nav.links');
    if (own) {
      own.classList.remove('links', 'scroll');
      own.classList.add('sn-row', 'sn-sub');
      own.setAttribute('aria-label', 'On this page');
      const lbl = document.createElement('span'); lbl.className = 'sn-lbl'; lbl.textContent = 'On this page:';
      own.prepend(lbl);
      inner.appendChild(own);
    }
    bar.appendChild(inner);
    document.body.prepend(bar);
    // Section links should land below the bar, not under it.
    const fit = () => { document.documentElement.style.scrollPaddingTop = (bar.offsetHeight + 8) + 'px'; };
    fit(); new ResizeObserver(fit).observe(bar);
  }
  document.readyState === 'loading' ? document.addEventListener('DOMContentLoaded', start) : start();
})();
