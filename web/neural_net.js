/* Shared neural trade intelligence canvas */
'use strict';

(function () {
  class NeuralNet {
    constructor(canvas, options = {}) {
      this.canvas = canvas;
      this.ctx = canvas.getContext('2d');
      this.nodes = [];
      this.particles = [];
      this.center = {x: 0, y: 0};
      this.W = 0;
      this.H = options.height || 380;
      this.hoveredPair = null;
      this.onPairClick = options.onPairClick || null;
      this._raf = null;

      this._resize();
      window.addEventListener('resize', () => this._resize());
      canvas.addEventListener('mousemove', e => this._onHover(e));
      canvas.addEventListener('mouseleave', () => {
        this.hoveredPair = null;
        this.canvas.style.cursor = 'default';
      });
      canvas.addEventListener('click', e => this._onClick(e));
    }

    _resize() {
      const dpr = window.devicePixelRatio || 1;
      const w = this.canvas.offsetWidth || 800;
      const h = this.H;
      this.canvas.width = w * dpr;
      this.canvas.height = h * dpr;
      this.canvas.style.height = h + 'px';
      this.ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      this.W = w;
      this.center = {x: w / 2, y: h / 2};
      this._layoutNodes();
    }

    _layoutNodes() {
      if (!this.nodes.length) return;
      const {x: cx, y: cy} = this.center;
      const n = this.nodes.length;
      const inner = Math.min(8, n);
      const outer = n - inner;
      // Spread nodes wider (using the full horizontal extent) so coin names
      // are readable and don't overlap. Ellipse: wider on X than on Y.
      const rx1 = this.W * 0.20;
      const ry1 = cy * 0.46;
      const rx2 = this.W * 0.42;
      const ry2 = cy * 0.82;
      for (let i = 0; i < n; i += 1) {
        let angle;
        let rx;
        let ry;
        let offset;
        if (i < inner) {
          angle = (i / inner) * Math.PI * 2 - Math.PI / 2;
          rx = rx1; ry = ry1; offset = 0;
        } else {
          const j = i - inner;
          // half-step rotation on the outer ring de-clusters labels
          angle = (j / Math.max(1, outer)) * Math.PI * 2 - Math.PI / 2 + (Math.PI / Math.max(1, outer));
          rx = rx2; ry = ry2; offset = 0;
        }
        this.nodes[i].x = cx + Math.cos(angle) * rx + offset;
        this.nodes[i].y = cy + Math.sin(angle) * ry;
      }
    }

    setData(workers, signals) {
      const wm = {};
      for (const w of (workers.scores || [])) wm[w.pair] = w;
      const pairs = Object.keys(wm).sort();
      const oldMap = {};
      for (const node of this.nodes) oldMap[node.pair] = node;
      this.nodes = pairs.map(pair => {
        const w = wm[pair] || {};
        const old = oldMap[pair] || {};
        return {
          pair,
          x: old.x || 0,
          y: old.y || 0,
          score: Number(w.score ?? 0),
          direction: w.direction || 'neutral',
          regime: w.regime || 'unknown',
          edgeCount: old.edgeCount || 0,
          topEdge: Number(w.top_edge || 0),
          updatedAt: Number(w.updated_at || 0),
        };
      });
      this._layoutNodes();
      this._spawnSignalParticles(signals || []);
    }

    setEdgeCounts(fps) {
      const counts = {};
      for (const fp of (fps || [])) counts[fp.pair] = (counts[fp.pair] || 0) + 1;
      for (const node of this.nodes) node.edgeCount = counts[node.pair] || 0;
    }

    // map: {SYMBOL: {verified, has_address}} — drives node coloring (verified contract = tradeable)
    setContracts(map) {
      const m = map || {};
      for (const node of this.nodes) {
        const sym = node.pair.replace('/USDT', '').toUpperCase();
        const c = m[sym] || {};
        node.hasContract = !!c.verified;
        // No on-chain address => we cannot trade this coin (rendered purple).
        node.hasAddress = !!c.has_address;
      }
    }

    _spawnSignalParticles(signals) {
      const now = Date.now() / 1000;
      for (const sig of signals) {
        const ts = Number(sig.dispatched_at || sig.generated_at || 0);
        if (!ts || now - ts > 900) continue;
        const node = this.nodes.find(n => n.pair === sig.pair);
        if (!node) continue;
        const age = now - ts;
        const t0 = Math.min(0.92, age / 90);
        if (this.particles.find(p => p.pair === sig.pair && Math.abs(p.t - t0) < 0.05)) continue;
        const active = sig.dispatch_mode === 'paper' || sig.dispatch_mode === 'live';
        const bullish = String(sig.direction || '').includes('bull') || String(sig.direction || '').includes('long');
        this.particles.push({
          x0: node.x,
          y0: node.y,
          x1: this.center.x,
          y1: this.center.y,
          t: t0,
          speed: 0.007,
          color: active ? (bullish ? '#69ffad' : '#ff5263') : 'rgba(80,230,255,.55)',
          pair: sig.pair,
        });
      }
    }

    _nodeAt(mx, my) {
      return this.nodes.find(n => Math.hypot(mx - n.x, my - n.y) < 20) || null;
    }

    _onHover(event) {
      const rect = this.canvas.getBoundingClientRect();
      this.hoveredPair = this._nodeAt(event.clientX - rect.left, event.clientY - rect.top);
      this.canvas.style.cursor = this.hoveredPair ? 'pointer' : 'default';
    }

    _onClick(event) {
      const rect = this.canvas.getBoundingClientRect();
      const node = this._nodeAt(event.clientX - rect.left, event.clientY - rect.top);
      if (node && this.onPairClick) this.onPairClick(node.pair);
    }

    draw() {
      const ctx = this.ctx;
      const cx = this.center.x;
      const cy = this.center.y;
      ctx.clearRect(0, 0, this.W, this.H);
      const pulse = (Math.sin(Date.now() / 800) + 1) / 2;

      const gradient = ctx.createRadialGradient(cx, cy, 10, cx, cy, Math.min(cx, cy) * 0.95);
      gradient.addColorStop(0, 'rgba(80,230,255,.13)');
      gradient.addColorStop(1, 'rgba(0,0,0,0)');
      ctx.fillStyle = gradient;
      ctx.fillRect(0, 0, this.W, this.H);

      for (const node of this.nodes) {
        const alpha = 0.08 + Math.min(0.18, node.score * 0.12);
        ctx.strokeStyle = `rgba(80,230,255,${alpha})`;
        ctx.beginPath();
        ctx.moveTo(cx, cy);
        ctx.lineTo(node.x, node.y);
        ctx.stroke();
      }

      this.particles = this.particles.filter(p => p.t < 1);
      for (const p of this.particles) {
        p.t += p.speed;
        const x = p.x0 + (p.x1 - p.x0) * p.t;
        const y = p.y0 + (p.y1 - p.y0) * p.t;
        ctx.fillStyle = p.color;
        ctx.beginPath();
        ctx.arc(x, y, 3.5, 0, Math.PI * 2);
        ctx.fill();
      }

      for (const node of this.nodes) {
        const score = Math.max(0, Math.min(1, node.score || 0));
        const hasData = score > 0 || node.edgeCount > 0 || (node.updatedAt || 0) > 0;
        // Purple = no on-chain address => won't trade (takes precedence over all
        // else, including magenta dead node). Magenta = dead node (no verified
        // contract AND no data). Otherwise neon: green when running hot, cyan
        // when tradeable/active.
        let color;
        if (!node.hasAddress)              color = '168,85,247';       // purple — no address, won't trade
        else if (!node.hasContract && !hasData) color = '255,64,200';  // magenta — dead node (no data)
        else if (score >= 0.5)             color = '105,255,173';      // neon green
        else                               color = '80,230,255';       // neon cyan
        const r = 7 + score * 9 + (this.hoveredPair?.pair === node.pair ? 4 : 0);
        ctx.fillStyle = `rgba(${color},.18)`;
        ctx.beginPath();
        ctx.arc(node.x, node.y, r + 8 + pulse * 3, 0, Math.PI * 2);
        ctx.fill();
        ctx.fillStyle = `rgb(${color})`;
        ctx.beginPath();
        ctx.arc(node.x, node.y, r, 0, Math.PI * 2);
        ctx.fill();
        // Readable label with a dark pill behind it so names never wash out.
        const label = node.pair.replace('/USDT', '');
        const hovered = this.hoveredPair?.pair === node.pair;
        ctx.font = `800 ${hovered ? 12 : 11}px ui-monospace,monospace`;
        ctx.textAlign = 'center';
        ctx.textBaseline = 'middle';
        const lw = ctx.measureText(label).width;
        const ly = node.y - r - 12;
        ctx.fillStyle = 'rgba(2,8,6,.78)';
        ctx.fillRect(node.x - lw / 2 - 5, ly - 8, lw + 10, 16);
        // Tint label violet for no-address nodes so "won't trade" reads on the name too.
        ctx.fillStyle = hovered ? '#ffffff' : (!node.hasAddress ? '#d6b4ff' : '#d8ffe9');
        ctx.fillText(label, node.x, ly);
        if (node.edgeCount > 0) {
          ctx.fillStyle = '#50e6ff';
          ctx.font = '700 8px ui-monospace,monospace';
          ctx.fillText(`${node.edgeCount} edge`, node.x, node.y + r + 11);
        }
        ctx.textBaseline = 'alphabetic';
      }

      ctx.fillStyle = 'rgba(80,230,255,.12)';
      ctx.beginPath();
      ctx.arc(cx, cy, 38 + pulse * 5, 0, Math.PI * 2);
      ctx.fill();
      ctx.strokeStyle = 'rgba(80,230,255,.55)';
      ctx.stroke();
      ctx.fillStyle = '#50e6ff';
      ctx.font = '800 10px ui-monospace,monospace';
      ctx.textAlign = 'center';
      ctx.fillText('ROUTER', cx, cy - 2);
      ctx.font = '700 7px ui-monospace,monospace';
      ctx.fillText('TWAK', cx, cy + 10);
    }

    start() {
      if (this._raf) return;
      const loop = () => {
        this.draw();
        this._raf = requestAnimationFrame(loop);
      };
      this._raf = requestAnimationFrame(loop);
    }
  }

  window.TwakNeuralNet = NeuralNet;
}());
