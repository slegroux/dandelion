// A sound or video keeps playing when the notebook around it is drawn again.
//
// Running a cell, a pin or an answer replaces the whole #stream, players included. So a
// player that was started is taken out before the swap and put in the place of its new
// copy after it, in the same step: the browser doesn't stop it. If its cell ran again or
// is gone, there is no such copy and it stops.
(function(){
  if(window.__media) return; window.__media = true;
  var kept = [];
  window.addEventListener('htmx:beforeSwap', function(e){
    var d = e.detail;
    if(!d.shouldSwap || !d.target || !d.target.querySelectorAll) return;
    d.target.querySelectorAll('audio[data-media],video[data-media]').forEach(function(p){
      if(p.paused && !p.currentTime) return;
      kept.push({el: p, on: !p.paused});
      p.remove();
    });
  });
  document.addEventListener('htmx:afterSwap', function(){
    var list = kept; kept = [];
    list.forEach(function(k){
      var now = document.querySelector('[data-media="' + k.el.getAttribute('data-media') + '"]');
      if(!now){ k.el.pause(); return; }
      now.replaceWith(k.el);
      if(k.on && k.el.paused) k.el.play().catch(function(){});
    });
  });

  // An output that runs scripts sits in a closed-off frame, which says how tall it is.
  window.addEventListener('message', function(e){
    var h = e.data && e.data.dandelionHeight;
    if(typeof h !== 'number' || !(h > 0)) return;
    document.querySelectorAll('iframe.cell-frame').forEach(function(f){
      if(f.contentWindow === e.source) f.style.height = Math.min(Math.ceil(h) + 2, 900) + 'px';
    });
  });
})();
