// Text being typed survives everything that replaces it on the page.
//
// Running a cell, an answer arriving or a pin all swap the whole #stream. An open cell
// editor in it would go, and what was typed with it. So the editor is taken out before
// the swap and put back into its cell after it: text, cursor and undo history stay.
// An action on that same cell that uses its source (run, convert, export…) sends the
// typed text along instead. A failed request puts nothing away and says so.
(function(){
  if(window.__drafts) return; window.__drafts = true;

  // Actions on a cell that take its text, or replace it: its editor closes.
  var TAKES = ['/cell/run', '/cell/save', '/cell/delete', '/cell/type', '/cell/export',
               '/cell/export-to', '/cell/fade', '/cell/check', '/cell/copy', '/cell/exec',
               '/cell/split'];
  // The ones that work on the stored source and don't post the text themselves.
  var NEEDS = ['/cell/type', '/cell/export', '/cell/export-to', '/cell/check', '/cell/copy', '/cell/fade'];
  // The ones that work on the stored AI answer: they get the text typed in its editor.
  var ANSWER = ['/cell/copy', '/cell/split'];

  function stream(){ return document.getElementById('stream'); }
  function idOf(row){ return row.id.replace('cell-', ''); }
  function cmOf(ta){
    var w = ta.nextElementSibling;
    return w && w.CodeMirror ? w.CodeMirror : null;
  }
  function current(ta){ var cm = cmOf(ta); if(cm) cm.save(); return ta.value; }
  // .value drops \r, so compare with it dropped on both sides.
  function plain(s){ return s.replace(/\r\n?/g, '\n'); }
  function dirty(ta){ return plain(current(ta)) !== plain(ta.defaultValue); }
  function focused(ta){
    var cm = cmOf(ta);
    return document.activeElement === ta || !!(cm && cm.hasFocus());
  }
  function editors(){
    var s = stream();
    return s ? Array.prototype.slice.call(s.querySelectorAll('.row textarea.cell-edit')) : [];
  }
  window.__dirtyEditors = function(){ return editors().filter(dirty); };

  window.__toast = function(text){
    var old = document.getElementById('toast'); if(old) old.remove();
    var d = document.createElement('div');
    d.id = 'toast'; d.className = 'toast'; d.setAttribute('role', 'alert'); d.textContent = text;
    document.body.appendChild(d);
    setTimeout(function(){ d.remove(); }, 6000);
  };

  function pathOf(cfg){ return ((cfg && cfg.path) || '').split('?')[0]; }
  function param(cfg, name){
    var p = cfg && cfg.parameters;
    return p ? (typeof p.get === 'function' ? p.get(name) : p[name]) : undefined;
  }

  document.addEventListener('htmx:configRequest', function(e){
    var d = e.detail;
    if(!d.parameters) return;
    if(ANSWER.indexOf(pathOf(d)) >= 0){
      var ans = document.getElementById('ta-ans-' + d.parameters.id);
      if(ans && dirty(ans)) d.parameters.answer = ans.value;
    }
    if(NEEDS.indexOf(pathOf(d)) < 0) return;
    var ta = document.getElementById('ta-' + d.parameters.id);
    if(ta && dirty(ta)) d.parameters.draft = ta.value;
  });

  // ---- around a swap of #stream ------------------------------------------------
  var kept = [];
  // On window, so that it runs after the listener on document that saves the scroll
  // position: taking editors out shortens the page.
  window.addEventListener('htmx:beforeSwap', function(e){
    var d = e.detail;
    if(!d.shouldSwap || !d.target || d.target.id !== 'stream') return;
    var takes = TAKES.indexOf(pathOf(d.requestConfig)) >= 0 ? String(param(d.requestConfig, 'id')) : null;
    kept = [];
    editors().forEach(function(ta){
      var row = ta.closest('.row'), had = focused(ta);
      // Saving the question leaves an edited answer open.
      var own = idOf(row) === takes && !(ta.name === 'output' && pathOf(d.requestConfig) === '/cell/save');
      if(own || !(dirty(ta) || had)) return;
      var cm = cmOf(ta), item = {id: idOf(row), ta: ta, cm: cm, had: had, dirty: dirty(ta),
        rev: row.getAttribute('data-rev'), sel: [ta.selectionStart, ta.selectionEnd]};
      if(cm && cm.state.completionActive) cm.state.completionActive.close();
      if(ta.name === 'output') item.answer = ta.closest('.answer');
      else { item.head = row.querySelector('.who'); item.cmEl = cm && cm.getWrapperElement(); }
      kept.push(item);
    });
    // Out of the page before htmx cleans up what it removes.
    kept.forEach(function(k){
      [k.answer, k.head, k.answer ? null : k.ta, k.cmEl].forEach(function(n){ if(n) n.remove(); });
    });
  });

  function putBack(k){
    var row = document.getElementById('cell-' + k.id);
    if(!row){ if(k.dirty) orphan(k.ta.value); return; }
    if(k.answer){                                     // an edited AI answer
      var now = document.getElementById('answer-' + k.id);
      if(!now){ if(k.dirty) orphan(k.ta.value); return; }
      if(now.getAttribute('data-rev') !== k.answer.getAttribute('data-rev')){
        if(!k.dirty) return;                          // rewritten meanwhile (by the AI): show it
        window.__toast('This answer changed while you were editing it. Save keeps your text, Cancel shows the new one.');
      }
      now.replaceWith(k.answer);
    } else {
      if(!k.dirty && row.getAttribute('data-rev') !== k.rev) return;   // changed meanwhile: show it
      var view = row.querySelector('.clickedit:not(.bubble)'), head = row.querySelector('.who');
      if(!view || !head){ if(k.dirty) orphan(k.ta.value); return; }
      ['.cell-num', '.tok', '.cell-state', '.ins-item.ctx', '.ins-item.pin'].forEach(function(s){
        var a = k.head.querySelector(s), b = head.querySelector(s);
        if(a && b) a.replaceWith(b);
      });
      head.replaceWith(k.head);
      view.replaceWith(k.ta);
      if(k.cmEl) k.ta.after(k.cmEl);
      row.classList.add('editing');
    }
    if(k.cm) k.cm.refresh();
    // The cursor goes back, unless this render opened another editor.
    if(k.had && !document.querySelector('#stream .cell-edit[data-fresh]')){
      if(k.cm) k.cm.focus();
      else { k.ta.focus({preventScroll: true}); k.ta.setSelectionRange(k.sel[0], k.sel[1]); }
    }
  }
  // Its cell is gone (deleted from another tab): the text goes to the message box.
  function orphan(text){
    var c = document.getElementById('composerInput');
    if(!c) return;
    var had = window.composerCM ? window.composerCM.getValue() : c.value;
    text = had ? had + '\n\n' + text : text;
    if(window.composerCM) window.composerCM.setValue(text); else c.value = text;
    window.__toast('The cell you were editing is gone. Its text is in the box below.');
  }
  document.addEventListener('htmx:afterSwap', function(){
    if(!kept.length) return;
    var list = kept; kept = [];
    list.forEach(putBack);
    var s = stream();
    if(s && window.__streamScroll != null) s.scrollTop = window.__streamScroll;
  });

  // ---- a request that failed ----------------------------------------------------
  function failed(e){
    var d = e.detail, path = pathOf(d.requestConfig) || (d.pathInfo && d.pathInfo.requestPath) || '';
    if(path.indexOf('/lease/status') === 0 || path.indexOf('/paper/status') === 0) return;   // polls
    document.querySelectorAll('#stream .thinking').forEach(function(t){
      if(!t.closest('[data-stream-url], .exec-live')) t.textContent = 'Not sent.';
    });
    if(path === '/send' && window.__restoreComposer) window.__restoreComposer();
    var why = d.xhr && d.xhr.status === 409 ? d.xhr.responseText : '';
    window.__toast(why || (d.xhr && d.xhr.status ? 'That failed (error ' + d.xhr.status + '). Nothing was changed on the page.'
                                                 : 'Dandelion is not answering. Is it still running?'));
  }
  ['htmx:responseError', 'htmx:sendError', 'htmx:timeout'].forEach(function(n){
    document.addEventListener(n, failed);
  });

  // ---- leaving the page ---------------------------------------------------------
  window.addEventListener('beforeunload', function(e){
    if(window.__dirtyEditors().length){ e.preventDefault(); e.returnValue = ''; }
  });
})();
