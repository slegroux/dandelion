
var composerCM = null;   // CodeMirror instance while the composer is in Code mode
var askHistory = (function(){      // Up/Down prompt recall; storage may be blocked
  var st; try { st = window.localStorage; } catch(e){}
  return window.AskHistory ? window.AskHistory(st) : null;
})();

// Drop an immediate "Thinking…" wheel into the stream the instant you send an
// Ask-AI prompt — before any server round-trip. The htmx response then swaps all
// of #stream and replaces it: with the streaming answer (Claude Max) or the final
// answer (blocking API models, which otherwise showed no indicator at all). So a
// wheel is always visible while you wait, regardless of model or speed.
function _showPendingSpinner(){
  var stream = document.getElementById('stream');
  if(!stream || document.getElementById('pending-spinner')) return;
  var box = stream.querySelector('.wrap') || stream;
  var d = document.createElement('div');
  d.id = 'pending-spinner'; d.className = 'row';
  d.innerHTML = '<div class="answer"><div class="bubble md"><span class="thinking">' +
                '<span class="spinner"></span>Thinking…</span></div></div>';
  box.appendChild(d);
  stream.scrollTop = stream.scrollHeight;
}
// Re-running an existing Ask-AI cell posts to the server and then swaps #stream,
// but until that lands the stale answer just sits there. If the first streamed
// token arrives quickly the server-rendered spinner only flashes, so a re-ask
// reads as "no spinner". Drop a wheel into the cell's answer bubble the instant
// you click — the same optimistic feedback the composer gets. The #stream swap
// then renders its own identical spinner, so the handoff is seamless.
function _showCellSpinner(id){
  var cell = document.getElementById('cell-' + id);
  if(!cell) return;
  var spin = '<span class="thinking"><span class="spinner"></span>Thinking…</span>';
  var bubble = cell.querySelector('.answer .bubble');
  if(bubble){ bubble.className = 'bubble md'; bubble.innerHTML = spin; return; }
  var ans = document.createElement('div');     // never-answered prompt: add a bubble
  ans.className = 'answer';
  ans.innerHTML = '<div class="bubble md">' + spin + '</div>';
  cell.appendChild(ans);
}
// A send that failed puts the text back (drafts.js calls this).
var _lastSent = null;
window.__restoreComposer = function(){
  var ta = document.getElementById('composerInput');
  if(!_lastSent || !ta || ta.value.trim()) return;
  setMode(_lastSent.mode);
  ta.value = _lastSent.text;
  if(composerCM) composerCM.setValue(_lastSent.text);
  if(window.__growComposer) window.__growComposer();
};
function _submitComposer(){
  if(composerCM) composerCM.save();                 // flush editor -> textarea
  var ta = document.getElementById('composerInput');
  if(!ta || !ta.value.trim()) return;
  // htmx queues a second post and reads the form only when it goes out, by then
  // emptied below: keep the text in the box until the first one is answered.
  if(document.getElementById('composerForm').classList.contains('htmx-request')) return;
  var isPrompt = (document.getElementById('msgType').value === 'prompt');
  if(askHistory){ if(isPrompt) askHistory.push(ta.value); else askHistory.reset(); }
  // requestSubmit() fires the submit event so htmx posts and swaps just #stream
  // (no full-page reload). htmx serializes the form synchronously, so it's safe
  // to clear the composer right after.
  _lastSent = {text: ta.value, mode: document.getElementById('msgType').value};
  document.getElementById('composerForm').requestSubmit();
  if(isPrompt) _showPendingSpinner();               // instant feedback until the swap lands
  ta.value = '';
  if(composerCM) composerCM.setValue('');
}
// A successful /send swaps #stream and so removes the optimistic spinner; but if
// the request errors (no swap), clear the stray wheel so it can't hang forever.
if(!window.__pendingSpinnerCleanup){
  window.__pendingSpinnerCleanup = true;
  document.addEventListener('htmx:afterRequest', function(){
    var s = document.getElementById('pending-spinner'); if(s) s.remove();
  });
}
function _initComposerCM(){
  var ta = document.getElementById('composerInput');
  if(!ta || composerCM || !window.CodeMirror) return;   // offline: stays a plain textarea
  composerCM = CodeMirror.fromTextArea(ta, {
    mode: 'python', theme: 'monokai', lineNumbers: false,
    viewportMargin: Infinity, indentUnit: 4, lineWrapping: true,
    placeholder: '# code…  Shift+Enter to run · Enter for newline · Tab switches mode',
    extraKeys: {
      'Shift-Enter': _submitComposer, 'Cmd-Enter': _submitComposer, 'Ctrl-Enter': _submitComposer,
      'Cmd-/': function(){ window.__toggleComment(composerCM); },
      'Ctrl-/': function(){ window.__toggleComment(composerCM); },
      'Tab': function(){ cycleMode(1); }, 'Shift-Tab': function(){ cycleMode(-1); }
    }
  });
  composerCM.on('change', function(){ composerCM.save(); });
  setTimeout(function(){ composerCM.refresh(); composerCM.focus(); }, 0);
}
function _destroyComposerCM(){
  if(!composerCM) return;
  composerCM.save();
  composerCM.toTextArea();                            // restore the plain textarea
  composerCM = null;
  var ta = document.getElementById('composerInput'); if(ta) ta.focus();
}
function setMode(v){
  document.getElementById('msgType').value = v;
  document.querySelectorAll('#modeChips .mode').forEach(function(el){
    el.classList.toggle('sel', el.getAttribute('data-val') === v);
  });
  if(v === 'code') _initComposerCM(); else _destroyComposerCM();
}
var COMPOSER_MODES = ['prompt','code','note'];   // order matches the chips: Ask AI / Code / Note
function cycleMode(dir){
  var i = COMPOSER_MODES.indexOf(document.getElementById('msgType').value);
  if(i < 0) i = 0;
  setMode(COMPOSER_MODES[(i + dir + COMPOSER_MODES.length) % COMPOSER_MODES.length]);
}
// Shared by the paper-panel toolbar and the dialog-stream selection bubble: drop a
// quoted passage into the composer as an Ask-AI prompt (switches to prompt mode,
// which also tears down the Code editor so the textarea holds the quote).
window.__askComposer = function(text){
  setMode('prompt');
  var ta = document.getElementById('composerInput');
  if(!ta) return;
  if(askHistory) askHistory.reset();
  var quote = String(text || '').split('\n').map(function(l){ return '> ' + l; }).join('\n');
  ta.value = quote + '\n\n';
  ta.focus(); ta.setSelectionRange(ta.value.length, ta.value.length);
  if(window.__growComposer) window.__growComposer();
  ta.scrollIntoView({block: 'center'});
};
// An example from the empty page: puts it in the box, ready to read, change and send.
window.__fillComposer = function(mode, text){
  setMode(mode);
  var ta = document.getElementById('composerInput');
  if(composerCM){ composerCM.setValue(text); composerCM.focus(); return; }
  if(!ta) return;
  ta.value = text; ta.focus();
  if(window.__growComposer) window.__growComposer();
};
(function(){
  var ta = document.getElementById('composerInput');
  if(!ta) return;
  // Grow with the text (field-sizing:content does this natively where supported;
  // this is the fallback), capped by the CSS max-height, after which it scrolls.
  function grow(){ ta.style.height = 'auto'; ta.style.height = ta.scrollHeight + 'px'; }
  ta.addEventListener('input', grow);
  window.__growComposer = grow;
  // Plain-textarea keys (Ask AI / Note, and the offline Code fallback).
  var arrowSeq = 0;                    // latest arrow keypress, for the deferred recall
  ta.addEventListener('keydown', function(e){
    if(e.key === 'Tab'){                 // Tab cycles Ask AI -> Code -> Note (Shift+Tab back)
      e.preventDefault();
      cycleMode(e.shiftKey ? -1 : 1);
      return;
    }
    if((e.key === 'ArrowUp' || e.key === 'ArrowDown') && askHistory &&
       !e.isComposing && e.keyCode !== 229 &&
       !e.shiftKey && !e.altKey && !e.ctrlKey && !e.metaKey &&
       document.getElementById('msgType').value === 'prompt' &&
       ta.selectionStart === ta.selectionEnd){
      // Shell-style recall. Empty or just-recalled text recalls at once. Otherwise
      // the browser moves the caret first; we recall only if it was already at the
      // top (Up) / bottom (Down) and couldn't move further. Wrapped lines count.
      var up = (e.key === 'ArrowUp');
      var recall = function(){
        var t = up ? askHistory.older(ta.value) : askHistory.newer(ta.value);
        if(t === null) return;
        ta.value = t;
        ta.setSelectionRange(t.length, t.length);
        if(window.__growComposer) window.__growComposer();
      };
      var seq = ++arrowSeq;
      if(askHistory.immediate(ta.value)){ e.preventDefault(); recall(); }
      else {
        var value = ta.value, before = ta.selectionStart;
        setTimeout(function(){
          // Skip if another arrow came in or the text changed meanwhile.
          if(seq !== arrowSeq || ta.value !== value) return;
          if(askHistory.atEdge(value, before, ta.selectionStart, up)) recall();
        }, 0);
      }
      return;
    }
    if(e.key === 'Enter'){
      // One notebook convention for every cell type: plain Enter = newline,
      // Shift/Cmd/Ctrl+Enter = run/send (Ask AI, Code, and Note all match).
      if(e.shiftKey || e.metaKey || e.ctrlKey){ e.preventDefault(); _submitComposer(); }
    }
  });
  // A message not sent yet waits for you when you come back to the dialog in this tab.
  var store = null; try { store = window.sessionStorage; } catch(e){}
  function draftKey(){
    var s = document.getElementById('stream');
    return 'dandelion_draft_' + (s ? s.getAttribute('data-dialog') : '');
  }
  var draft = store && store.getItem(draftKey());
  if(draft){
    try { draft = JSON.parse(draft); setMode(draft.mode); ta.value = draft.text;
          if(composerCM) composerCM.setValue(draft.text); } catch(e){}
  }
  window.addEventListener('pagehide', function(){
    if(!store) return;
    try {
      if(composerCM) composerCM.save();
      if(ta.value.trim()) store.setItem(draftKey(), JSON.stringify(
        {text: ta.value, mode: document.getElementById('msgType').value}));
      else store.removeItem(draftKey());
    } catch(e){}
  });
  if(document.getElementById('msgType').value === 'code') _initComposerCM();  // sticky Code mode
  else ta.focus();
})();

// No Shift key on a phone's keyboard: there the Send button is the way.
(function(){
  var ta = document.getElementById('composerInput');
  try { if(ta && window.matchMedia('(hover: none)').matches) ta.placeholder = 'Ask, write code, or add a note…'; }
  catch(e){}
})();
