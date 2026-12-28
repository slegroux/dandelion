// Dropdown menus (<details class="ins"> on cells, <details class="export"> in the top
// bar): one open at a time, closed by a click elsewhere or Esc, scrolled into view.
(function(){
  var MENU = 'details.ins[open], details.export[open]';
  function closeAll(keep){
    var n = 0;
    document.querySelectorAll(MENU).forEach(function(d){
      if(!keep || !d.contains(keep)){ d.removeAttribute('open'); n++; }
    });
    return n;
  }
  document.addEventListener('click', function(e){ closeAll(e.target); });
  document.addEventListener('keydown', function(e){
    // Esc in a menu closes it and does nothing else (it also leaves the editor).
    if(e.key === 'Escape' && closeAll(null)){ e.preventDefault(); e.stopPropagation(); }
  }, true);
  document.addEventListener('toggle', function(e){      // does not bubble: capture
    var d = e.target;
    if(!d.open || !d.matches || !d.matches('#stream details.ins')) return;
    var menu = d.lastElementChild;
    if(!menu) return;
    menu.style.top = '';
    if(getComputedStyle(menu).position === 'fixed'){      // phone: pinned to the screen, not the page
      var r = menu.getBoundingClientRect(), room = window.innerHeight - 10;
      if(r.bottom > room) menu.style.top = Math.max(10, room - r.height) + 'px';
    } else menu.scrollIntoView({block: 'nearest'});
  }, true);
})();
