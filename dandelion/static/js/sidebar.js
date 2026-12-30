
// Preserve the sidebar's scroll position across the full-page navigation that
// opening a dialog triggers (/open returns a fresh Page(), so .side re-renders
// from scrollTop 0 — which made clicking a dialog near the bottom jump the menu
// back to the top). Save on scroll, restore on load, from sessionStorage.
(function(){
  var KEY = 'sk_side_scroll';
  var side = document.querySelector('.side');
  if(!side) return;
  var y = sessionStorage.getItem(KEY);
  if(y !== null) side.scrollTop = +y;   // this script tag is the last child of
                                        // .side, so the list already exists here
  side.addEventListener('scroll', function(){
    sessionStorage.setItem(KEY, side.scrollTop);
  }, {passive: true});
})();

(function(){
  if(window.__sidebarSel) return; window.__sidebarSel = true;
  var sel = new Set(), anchor = null, picking = false;   // picking: a plain click selects too
  function links(){ return Array.prototype.slice.call(
    document.querySelectorAll('.side .conv-row a.conv')); }
  // rows the user can actually see (the filter hides the rest): a range select
  // must never reach into hidden rows, or Delete would remove dialogs off-screen
  function visibleLinks(){ return links().filter(function(a){ return a.offsetParent !== null; }); }
  function nameOf(a){ return decodeURIComponent(
    (a.getAttribute('href') || '').replace('/open?dialog=', '')); }
  function paint(){
    if(!sel.size) picking = false;
    links().forEach(function(a){ a.closest('.conv-row').classList.toggle('sel', sel.has(nameOf(a))); });
    var bar = document.getElementById('selBar');
    if(bar){ bar.style.display = sel.size ? 'flex' : 'none';
             var c = document.getElementById('selCount');
             if(c) c.textContent = sel.size + ' selected'; }
  }
  function deleteDialogs(targets, what){
    if(!targets.length) return;
    what = what || (targets.length === 1 ? '“' + targets[0].split('/').pop() + '”' : targets.length + ' dialogs');
    if(!confirm('Delete ' + what + '? You can undo this for 10 minutes.')) return;
    var f = document.createElement('form'); f.method = 'POST'; f.action = '/dialog/delete-bulk';
    var i = document.createElement('input'); i.type = 'hidden'; i.name = 'names';
    i.value = JSON.stringify(targets);
    f.appendChild(i); document.body.appendChild(f); f.submit();
  }
  window.__dialogSel = function(){ return Array.from(sel); };
  window.__clearDialogSel = function(){ sel.clear(); anchor = null; paint(); };
  window.__deleteDialogs = deleteDialogs;
  window.__startDialogSel = function(name){ picking = true; sel.add(name); anchor = name; paint(); };
  document.addEventListener('keydown', function(e){
    if(e.key !== 'Escape' || !sel.size || /^(INPUT|TEXTAREA|SELECT)$/.test(e.target.tagName)) return;
    if(!document.querySelector('#grpMenu, .conv-actions[open]')) window.__clearDialogSel();
  });
  window.__deleteDialogSel = function(){ deleteDialogs(Array.from(sel)); };
  // ⌘⌫ (Ctrl+⌫) deletes what is highlighted in the list: the selection, else the row
  // reached with Tab, else the open dialog. In a text box it erases text, as everywhere.
  // The message box has the focus when a page opens, so while it's empty the key counts
  // too, except right after typing (a second ⌘⌫ to clear the text).
  var typed = 0;
  document.addEventListener('keydown', function(e){
    var t = e.target, box = t.closest && t.closest('.composer');
    var quiet = Date.now() - typed > 2000;
    if(box && !/^(Meta|Control|Shift|Alt)$/.test(e.key)) typed = Date.now();
    if(e.key !== 'Backspace' || !(e.metaKey || e.ctrlKey) || e.altKey || e.shiftKey || e.repeat) return;
    if(window.__inEditor(t)){
      var cm = window.composerCM, ta = document.getElementById('composerInput');
      if(!box || !quiet || t.tagName === 'SELECT' || (cm ? cm.getValue() : ta.value)) return;
    }
    var list = Array.from(sel);
    if(!list.length){
      var inSide = t.closest && t.closest('.side');
      if(!inSide && document.querySelector('#stream .row.selected')) return;   // a cell is highlighted
      var row = inSide && t.matches(':focus-visible') && t.closest('.conv-row');
      var open = document.getElementById('stream').getAttribute('data-dialog');
      var name = row ? row.dataset.dialog : open;
      if(!visibleLinks().some(function(a){ return nameOf(a) === name; })) return;
      list = [name];
    }
    e.preventDefault(); typed = 0;
    deleteDialogs(list);
  }, true);
  document.addEventListener('click', function(e){
    // a row's ⋯ Delete: delete the whole selection if this row is part of it,
    // otherwise just this one.
    var del = e.target.closest && e.target.closest('.conv-del');
    if(del){
      e.preventDefault();
      var name = del.getAttribute('data-dialog');
      deleteDialogs(sel.size && sel.has(name) ? Array.from(sel) : [name]);
      return;
    }
    var a = e.target.closest && e.target.closest('.side .conv-row a.conv');
    if(!a || !(picking || e.shiftKey || e.metaKey || e.ctrlKey)) return;   // plain click navigates
    e.preventDefault();
    var names = visibleLinks().map(nameOf), nm = nameOf(a), i = names.indexOf(nm);
    var ai = anchor === null ? -1 : names.indexOf(anchor);
    if(e.shiftKey && ai !== -1){
      var lo = Math.min(ai, i), hi = Math.max(ai, i);
      for(var k = lo; k <= hi; k++) sel.add(names[k]);
    } else {
      if(sel.has(nm)) sel.delete(nm); else sel.add(nm);
      anchor = nm;
    }
    paint();
  });
})();

// Filter the dialog tree as you type. Matches the full dialog path (so "audio"
// finds everything under an audio folder), hides folders with no match and the
// Recent list (it would only duplicate matches), and restores folders' own
// open/closed state when the box is cleared. Esc clears.
window.__filterDialogs = function(q){
  var side = document.querySelector('.side'); if(!side) return;
  q = (q || '').trim().toLowerCase();
  // a selection made under a different filter could include rows now hidden
  if(window.__clearDialogSel) window.__clearDialogSel();
  var recent = side.querySelector('.recent');
  if(recent) recent.style.display = q ? 'none' : '';
  var any = false;
  side.querySelectorAll('.folder').forEach(function(f){
    if(q){ if(f.dataset.wasOpen === undefined) f.dataset.wasOpen = f.open ? '1' : '0'; f.open = true; }
    else if(f.dataset.wasOpen !== undefined){ f.open = f.dataset.wasOpen === '1'; delete f.dataset.wasOpen; }
  });
  side.querySelectorAll('.conv-row').forEach(function(r){
    if(recent && recent.contains(r)) return;
    var a = r.querySelector('a.conv');
    var name = a ? decodeURIComponent((a.getAttribute('href') || '').replace('/open?dialog=', '')) : '';
    var hit = !q || name.toLowerCase().indexOf(q) !== -1;
    r.style.display = hit ? '' : 'none';
    if(hit) any = true;
  });
  // deepest folders first, so a parent sees its children's final visibility
  Array.prototype.slice.call(side.querySelectorAll('.folder')).reverse().forEach(function(f){
    var body = f.querySelector(':scope > .folder-body') || f;
    var vis = Array.prototype.some.call(body.children, function(c){
      return (c.classList.contains('conv-row') || c.classList.contains('folder')) && c.style.display !== 'none';
    });
    f.style.display = (!q || vis) ? '' : 'none';
  });
  var none = document.getElementById('sideNoMatch');
  if(none) none.style.display = (q && !any) ? '' : 'none';
};
(function(){
  var box = document.getElementById('sideFilter'); if(!box) return;
  box.addEventListener('keydown', function(e){
    if(e.key === 'Escape'){ box.value = ''; window.__filterDialogs(''); box.blur(); e.stopPropagation(); }
    if(e.key === 'Enter'){                     // open the first visible match
      var first = Array.prototype.find.call(document.querySelectorAll('.side .conv-row'), function(r){
        return r.offsetParent !== null && !r.closest('.recent'); });
      var a = first && first.querySelector('a.conv'); if(a) location.href = a.href;
    }
  });
})();

// Sidebar editing, Claude-projects style: rename dialogs and folders in place,
// create a folder, move dialogs to another folder, drag to re-order. A folder (a
// "group" in the code) is
// its dialogs' name prefix; the order and collapsed state live in groups.json.
(function(){
  if(window.__sidebarEdit) return; window.__sidebarEdit = true;
  var side = document.querySelector('.side'); if(!side) return;
  function post(url, data){
    return fetch(url, {method: 'POST', body: new URLSearchParams(data)})
      .then(function(r){ return r.json().catch(function(){ return {ok: false, error: 'HTTP ' + r.status}; }); })
      .catch(function(){ return {ok: false, error: 'The app did not answer.'}; });
  }
  // After an edit, go to the dialog this tab should show (the server says which).
  // Never reload: the current URL may name a dialog that was just renamed, and
  // opening it again would recreate it empty.
  function done(res){
    if(!res || !res.ok){ alert((res && res.error) || 'That did not work.'); return; }
    location.href = res.open ? '/open?dialog=' + encodeURIComponent(res.open) : '/';
  }
  function parentOf(p){ var i = p.lastIndexOf('/'); return i < 0 ? '' : p.slice(0, i); }
  // Names are relative to where you are: "sub/name" inside `p` is `p/sub/name`.
  function under(parent, v){ return parent ? parent + '/' + v : v; }
  function closeMenus(keep){
    side.querySelectorAll('details.conv-actions[open]').forEach(function(d){
      if(!(keep && d.contains(keep))) d.open = false; });
    var m = document.getElementById('grpMenu');
    if(m){ var b = document.querySelector('.grp-dots[aria-expanded="true"]'); if(b) b.setAttribute('aria-expanded', 'false'); m.remove(); }
  }
  // A text field floated over `anchor`: Enter or leaving the field commits,
  // Esc cancels. Nothing is sent when the value is unchanged.
  function edit(anchor, value, commit, opts){
    opts = opts || {};
    closeMenus();
    var r = anchor.getBoundingClientRect();
    var inp = document.createElement('input');
    inp.type = 'text'; inp.className = 'side-edit'; inp.value = value; inp.spellcheck = false;
    if(opts.placeholder) inp.placeholder = opts.placeholder;
    inp.setAttribute('aria-label', opts.label || 'Name');
    function place(){
      var r = anchor.getBoundingClientRect();
      inp.style.left = r.left + 'px'; inp.style.top = r.top + 'px';
      inp.style.width = Math.max(r.width, 200) + 'px'; inp.style.height = Math.max(r.height, 30) + 'px';
    }
    place(); side.addEventListener('scroll', place, {passive: true});   // stay on the row
    document.body.appendChild(inp); inp.focus(); inp.select();
    var over = false;
    function finish(ok){
      if(over) return; over = true;
      side.removeEventListener('scroll', place);
      var v = inp.value.trim(); inp.remove();
      if(ok && v && v !== value) commit(v);
    }
    inp.addEventListener('keydown', function(e){
      e.stopPropagation();
      if(e.key === 'Enter'){ e.preventDefault(); finish(true); }
      if(e.key === 'Escape'){ e.preventDefault(); finish(false); }
    });
    inp.addEventListener('blur', function(){
      // switching windows is not "done": keep the field and come back to it
      if(!document.hasFocus()){ window.addEventListener('focus', function(){ if(!over) inp.focus(); }, {once: true}); return; }
      finish(true);
    });
  }
  function renameDialog(row){
    var full = row.dataset.dialog;
    edit(row, row.dataset.leaf, function(v){
      post('/dialog/rename-to', {old: full, new: under(parentOf(full), v)}).then(done);
    }, {label: 'Dialog name'});
  }
  function moveDialog(row){
    moveDialogs(row, withSelection(row.dataset.dialog));
  }
  // `name`, or the whole selection if it is part of it (as Delete does)
  function withSelection(name){
    var sel = window.__dialogSel(); return sel.indexOf(name) < 0 ? [name] : sel; }
  function moveTo(names, folder){ return post('/dialog/move', {names: JSON.stringify(names), group: folder}); }
  function moveDialogs(anchor, names){
    if(!names.length) return;
    var from = parentOf(names[0]), same = names.every(function(n){ return parentOf(n) === from; });
    pickFolder(anchor, function(f){ return !(same && f === from); },
      function(f){ moveTo(names, f).then(done); });
  }
  function moveFolder(path, to){
    return post('/group/rename', {old: path, new: under(to, path.split('/').pop())}); }
  function within(f, path){ return f === path || f.indexOf(path + '/') === 0; }
  // Below `r`, or above it when there is no room; always inside the window.
  function placeMenu(m, r){
    var w = m.offsetWidth, h = m.offsetHeight, top = r.bottom + 4;
    if(top + h > innerHeight - 8) top = Math.max(8, Math.min(r.top - h - 4, innerHeight - h - 8));
    m.style.top = top + 'px'; m.style.right = 'auto';
    m.style.left = Math.max(8, Math.min(r.right - w, innerWidth - w - 8)) + 'px';
  }
  // Choose a folder: type to narrow the list, or to name a new one. `ok(path)` says
  // which can be chosen ('' = the top level).
  function pickFolder(anchor, ok, commit){
    closeMenus();
    var box = document.createElement('div'); box.className = 'folder-pick';
    box.setAttribute('role', 'dialog'); box.setAttribute('aria-label', 'Move to folder');
    var inp = document.createElement('input'); inp.type = 'text'; inp.spellcheck = false;
    inp.placeholder = 'Find or create a folder'; inp.setAttribute('aria-label', 'Find or create a folder');
    var list = document.createElement('div'); list.className = 'folder-list';
    box.appendChild(inp); box.appendChild(list); document.body.appendChild(box);
    var all = Array.prototype.map.call(document.querySelectorAll('#groupList option'), function(o){ return o.value; });
    var at = -1;
    function close(){ document.removeEventListener('mousedown', outside, true); box.remove(); }
    function outside(e){ if(!box.contains(e.target)) close(); }
    function mark(i){
      var b = list.children; if(!b.length) return;
      at = (i + b.length) % b.length;
      Array.prototype.forEach.call(b, function(x, k){ x.classList.toggle('on', k === at); });
      b[at].scrollIntoView({block: 'nearest'});
    }
    function add(text, value, cls){
      var b = document.createElement('button'); b.type = 'button'; b.textContent = text; b.className = cls || '';
      b.addEventListener('click', function(e){ e.stopPropagation(); close(); commit(value); });
      list.appendChild(b);
    }
    function draw(){
      var v = inp.value.trim(), q = v.toLowerCase(); list.textContent = ''; at = -1;
      if(!q && ok('')) add('Top level (no folder)', '', 'quiet');
      all.filter(function(f){ return ok(f) && f.toLowerCase().indexOf(q) !== -1; })
        .sort(function(a, b){ return (b.toLowerCase() === q) - (a.toLowerCase() === q); })
        .forEach(function(f){ add(f, f); });
      if(v && all.indexOf(v) < 0) add('New folder “' + v + '”', v, 'new');
      if(q) mark(0);
    }
    inp.addEventListener('input', draw);
    box.addEventListener('keydown', function(e){
      e.stopPropagation();
      if(e.key === 'ArrowDown' || e.key === 'ArrowUp'){ e.preventDefault(); mark(e.key === 'ArrowDown' ? at + 1 : Math.max(at, 0) - 1); inp.focus(); }
      else if(e.key === 'Enter' && e.target === inp){ e.preventDefault(); if(list.children[at]) list.children[at].click(); }
      else if(e.key === 'Escape'){ e.preventDefault(); close(); }
    });
    document.addEventListener('mousedown', outside, true);
    draw(); placeMenu(box, anchor.getBoundingClientRect()); inp.focus();
  }
  function renameGroup(folder){
    var path = folder.dataset.path;
    edit(folder.querySelector('summary'), folder.dataset.seg, function(v){
      post('/group/rename', {old: path, new: under(parentOf(path), v)}).then(done);
    }, {label: 'Folder name'});
  }
  function newGroup(anchor, parent){
    edit(anchor, '', function(v){
      post('/group/new', {name: under(parent, v)}).then(done);
    }, {placeholder: parent ? 'New folder in ' + parent : 'New folder name', label: 'New folder name'});
  }
  function groupMenu(btn){
    var open = btn.getAttribute('aria-expanded') === 'true';
    closeMenus(); if(open) return;
    var folder = btn.closest('.folder'), path = folder.dataset.path;
    var m = document.createElement('div'); m.id = 'grpMenu'; m.className = 'grp-menu'; m.setAttribute('role', 'menu');
    [['New dialog here', function(){ post('/group/new', {name: path}).then(done); }],
     ['New folder inside', function(){ newGroup(folder.querySelector('summary'), path); }],
     ['Rename folder', function(){ renameGroup(folder); }],
     ['Move folder…', function(){ pickFolder(btn,
       function(f){ return f !== parentOf(path) && !within(f, path); },
       function(f){ moveFolder(path, f).then(done); }); }],
     ['Delete folder', function(){
       var all = Array.prototype.map.call(folder.querySelectorAll('.conv-row'), function(r){ return r.dataset.dialog; });
       window.__deleteDialogs(all, 'the folder “' + folder.dataset.seg + '” and ' +
         (all.length === 1 ? 'the dialog' : 'the ' + all.length + ' dialogs') + ' in it'); }]].forEach(function(it){
      var b = document.createElement('button'); b.type = 'button'; b.textContent = it[0]; b.setAttribute('role', 'menuitem');
      if(it[0] === 'Delete folder') b.className = 'danger';
      b.addEventListener('click', function(e){ e.stopPropagation(); closeMenus(); it[1](); });
      m.appendChild(b);
    });
    document.body.appendChild(m); placeMenu(m, btn.getBoundingClientRect()); btn.setAttribute('aria-expanded', 'true');
    var items = Array.prototype.slice.call(m.querySelectorAll('button'));
    m.addEventListener('keydown', function(e){          // arrows move, Esc returns, Tab leaves
      var i = items.indexOf(document.activeElement);
      if(e.key === 'ArrowDown' || e.key === 'ArrowUp'){
        e.preventDefault(); items[(i + (e.key === 'ArrowDown' ? 1 : items.length - 1)) % items.length].focus(); }
      else if(e.key === 'Escape'){ e.preventDefault(); e.stopPropagation(); closeMenus(); btn.focus(); }
      else if(e.key === 'Tab'){ closeMenus(); }
    });
    if(items[0]) items[0].focus();
  }
  document.addEventListener('click', function(e){
    var t = e.target.closest ? e.target : null; if(!t) return;
    var b;
    if((b = t.closest('.grp-dots'))){ e.preventDefault(); e.stopPropagation(); groupMenu(b); return; }
    if((b = t.closest('.grp-new'))){ e.preventDefault(); newGroup(b.closest('.seclabel'), ''); return; }
    if((b = t.closest('.grp-add'))){ e.preventDefault(); post('/group/new', {name: b.closest('.folder').dataset.path}).then(done); return; }
    if((b = t.closest('.conv-select'))){ e.preventDefault(); closeMenus(); window.__startDialogSel(b.dataset.dialog); return; }
    if((b = t.closest('.sel-move'))){ e.preventDefault(); moveDialogs(b.closest('.sel-bar'), window.__dialogSel()); return; }
    if((b = t.closest('.conv-rename'))){ e.preventDefault(); renameDialog(b.closest('.conv-row')); return; }
    if((b = t.closest('.conv-move'))){ e.preventDefault(); moveDialog(b.closest('.conv-row')); return; }
    if(!t.closest('#grpMenu')) closeMenus(t);        // leave the ⋯ being clicked to its own toggle
  });
  document.addEventListener('keydown', function(e){ if(e.key === 'Escape') closeMenus(); });
  // A dialog's ⋯ menu floats over the list: inside it, the list's edge cut it off.
  side.addEventListener('toggle', function(e){
    var d = e.target;
    if(d.open && d.classList.contains('conv-actions'))
      placeMenu(d.querySelector('.conv-menu'), d.querySelector('summary').getBoundingClientRect());
  }, true);
  side.addEventListener('scroll', function(){ closeMenus(); }, {passive: true});
  // Remember collapsed groups (not while the filter has opened everything).
  // Browsers fire 'toggle' for every open <details> as the page renders, so only
  // a change from the last saved state is sent.
  side.querySelectorAll('.folder').forEach(function(f){ f.dataset.savedOpen = f.open ? '1' : '0'; });
  side.addEventListener('toggle', function(e){
    var f = e.target;
    if(!f.classList || !f.classList.contains('folder')) return;
    var q = document.getElementById('sideFilter'); if(q && q.value.trim()) return;
    var now = f.open ? '1' : '0';
    if(now === f.dataset.savedOpen) return;
    f.dataset.savedOpen = now;
    post('/group/collapse', {path: f.dataset.path, collapsed: f.open ? 0 : 1});
  }, true);
  // Drag to re-order. Dialogs can also be dropped into another folder (a move); a
  // folder moves by being dropped onto another's header.
  if(!window.Sortable) return;
  function keys(el){
    return Array.prototype.filter.call(el.children, function(c){
      return c.classList.contains('conv-row') || c.classList.contains('folder'); })
      .map(function(c){ return c.classList.contains('folder') ? 'f:' + c.dataset.seg : 'd:' + c.dataset.leaf; });
  }
  // Dropping a dialog or a folder ONTO a folder's header moves it into that folder (as in
  // Claude's projects), open or collapsed. Hovering a collapsed group's header
  // for a moment springs it open (for this view only) so it can be placed inside.
  var dragRow = null, dropInto = null, spring = null;
  function clearDropInto(){
    if(dropInto) dropInto.classList.remove('drop-into');
    dropInto = null; clearTimeout(spring);
  }
  function trackHeader(e){
    if(!dragRow) return;
    var p = e.touches ? e.touches[0] : e;
    var el = document.elementFromPoint(p.clientX, p.clientY);
    var head = el && el.closest && el.closest('.tree-root summary.folder-label');
    var folder = head && head.parentElement;
    var p0 = dragRow.dataset.dialog || dragRow.dataset.path;
    if(folder && (folder.dataset.path === parentOf(p0)                       // already there
                  || dragRow.dataset.path && within(folder.dataset.path, p0))) head = null;   // or itself
    if(head === dropInto) return;
    clearDropInto();
    if(!head) return;
    dropInto = head; head.classList.add('drop-into');
    if(!folder.open) spring = setTimeout(function(){
      folder.dataset.savedOpen = '1';          // a temporary peek: don't save it as expanded
      folder.open = true; }, 550);
  }
  document.addEventListener('mousemove', trackHeader, true);
  document.addEventListener('touchmove', trackHeader, {capture: true, passive: true});
  side.querySelectorAll('.tree-root, .folder-body').forEach(function(el){
    Sortable.create(el, {
      group: {name: 'dialogs', pull: true, put: function(to, from, drag){
        return drag.classList.contains('conv-row') || to.el === from.el; }},
      draggable: '.conv-row, .folder', animation: 120, delay: 180, delayOnTouchOnly: true,
      forceFallback: true, fallbackTolerance: 4,     // mouse-driven drag: reliable in nested lists and on touch
      fallbackOnBody: true, swapThreshold: 0.6, emptyInsertThreshold: 8,
      ghostClass: 'drag-ghost', chosenClass: 'drag-chosen',
      filter: 'input, .conv-actions, .grp-dots, .grp-add', preventOnFilter: false,
      onStart: function(evt){ dragRow = evt.item; },
      onMove: function(){ return !dropInto; },  // over a header: keep the list still
      onEnd: function(evt){
        var item = evt.item, to = evt.to, from = evt.from;
        var target = dropInto && dropInto.parentElement.dataset.path;
        dragRow = null; clearDropInto();
        if(target !== undefined && target !== null){
          // the mouse-up lands on the header as a click: don't let it toggle the group
          document.addEventListener('click', function swallow(e){
            if(e.target.closest && e.target.closest('summary')){ e.preventDefault(); e.stopPropagation(); }
          }, {capture: true, once: true});
          (item.dataset.path ? moveFolder(item.dataset.path, target)
            : moveTo(withSelection(item.dataset.dialog), target)).then(function(r){
            if(!r || !r.ok){ done(r); location.reload(); return; } done(r); });
          return;
        }
        if(to === from && evt.oldIndex === evt.newIndex) return;
        function saveOrder(){ return post('/sidebar/order', {parent: to.dataset.parent, keys: JSON.stringify(keys(to))}); }
        if(to !== from && item.classList.contains('conv-row')){
          // move first; record the new place only if the move succeeded
          moveTo(withSelection(item.dataset.dialog), to.dataset.parent).then(function(r){
            if(!r || !r.ok){ done(r); location.reload(); return; }
            saveOrder().then(function(){ done(r); });
          });
        } else { saveOrder(); }
      }
    });
  });
})();

// A new dialog names itself after its first question or heading: the swapped-in #stream
// says so (data-was), and the rest of the page follows without a reload.
document.addEventListener('htmx:afterSwap', function(){
  var s = document.getElementById('stream'), was = s && s.getAttribute('data-was');
  if(!was) return;
  s.removeAttribute('data-was');
  var name = s.getAttribute('data-dialog'), leaf = name.split('/').pop();
  history.replaceState(null, '', '/open?dialog=' + encodeURIComponent(name) + location.hash);
  if(window.__clearDialogSel) window.__clearDialogSel();      // it may hold the old name
  var form = document.querySelector('.title-form'), box = form && form.elements['new'];
  if(form){
    if(box.value === box.defaultValue) box.value = name;      // not while it's being typed in
    box.defaultValue = name;
    form.elements['old'].value = name;
  }
  document.querySelectorAll('.side .conv-row').forEach(function(row){
    if(row.dataset.dialog !== was) return;
    var a = row.querySelector('a.conv');
    a.firstChild.nodeValue = leaf; a.title = name;
    a.setAttribute('href', '/open?dialog=' + encodeURIComponent(name));
    row.dataset.dialog = name; row.dataset.leaf = leaf;
    row.querySelector('.conv-dots').setAttribute('aria-label', 'Actions for ' + leaf);
    row.querySelectorAll('[data-dialog]').forEach(function(b){ b.dataset.dialog = name; });
    row.querySelectorAll('input[name=dialog]').forEach(function(i){ i.value = name; });
    row.querySelectorAll('a[href^="/dialog/export"]').forEach(function(x){
      x.setAttribute('href', '/dialog/export/ipynb?dialog=' + encodeURIComponent(name)); });
  });
});
