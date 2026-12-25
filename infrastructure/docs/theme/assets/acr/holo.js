// The hologram on the home page: a twisted glass ring with thin-film colours, drawn in WebGL.
// No library. It leans towards the pointer, pauses off screen, and is a still image with
// reduced motion or when the machine is too slow to animate it.
// Without WebGL, or with only a software renderer, the CSS fallback behind the canvas stays visible.
(function () {
  const canvas = document.querySelector('.holo');
  const gl = canvas && canvas.getContext('webgl', { alpha: true, premultipliedAlpha: true, powerPreference: 'low-power', failIfMajorPerformanceCaveat: true });
  if (!gl) return;
  const info = gl.getExtension('WEBGL_debug_renderer_info');
  if (/swiftshader|llvmpipe|softpipe|software/i.test(gl.getParameter(info ? info.UNMASKED_RENDERER_WEBGL : gl.RENDERER))) return;
  const vertex = 'attribute vec2 p; void main() { gl_Position = vec4(p, 0., 1.); }';
  const fragment = `precision highp float;
    uniform vec2 size, lean; uniform float t, light;
    mat2 rot(float a) { float c = cos(a), s = sin(a); return mat2(c, -s, s, c); }
    float ring(vec3 p) {
      p.yz *= rot(.55 + lean.y); p.xz *= rot(-.5 + lean.x + .25 * sin(t * .35));
      float a = atan(p.y, p.x);
      vec2 q = vec2(length(p.xy) - 1.08, p.z) * rot(a * 1.5 + t * .3);
      vec2 d = abs(q) - vec2(.25, .035);
      return (length(max(d, 0.)) + min(max(d.x, d.y), 0.) - .035) * .6;
    }
    vec3 normal(vec3 p) {
      vec2 e = vec2(.002, 0.);
      return normalize(vec3(ring(p + e.xyy) - ring(p - e.xyy), ring(p + e.yxy) - ring(p - e.yxy), ring(p + e.yyx) - ring(p - e.yyx)));
    }
    void main() {
      vec2 uv = (gl_FragCoord.xy * 2. - size) / min(size.x, size.y);
      vec3 eye = vec3(0., 0., 4.2), ray = normalize(vec3(uv, -2.7));
      vec4 sum = vec4(0.); float z = 2.4, near = 9.; bool inside = false;
      for (int i = 0; i < 110; i++) {
        vec3 p = eye + ray * z; float d = ring(p);
        near = min(near, d);
        if (d < .002 && !inside) {
          inside = true;
          vec3 n = normal(p); float facing = abs(dot(n, ray)), edge = pow(1. - facing, 2.2);
          vec3 film = .5 + .5 * cos(6.2832 * (facing * 1.15 + n.y * .32 + p.x * .16 + t * .035 + vec3(0., .33, .62)));
          film = mix(film, vec3(1.), mix(.36, .22, light));
          float shine = pow(max(dot(reflect(ray, n), normalize(vec3(.5, .9, .6))), 0.), 28.);
          float a = clamp(mix(.46, .5, light) + edge * .5 + shine, 0., 1.);
          vec3 c = mix(film * (.75 + edge * .7), film * .82, light) + shine;
          sum += (1. - sum.a) * vec4(min(c, 1.) * a, a);
          if (sum.a > .96) break;
        } else if (d > .006) inside = false;
        z += max(abs(d), .006);
        if (z > 6.4) break;
      }
      // A soft halo outside the ring, which also smooths its outline.
      vec3 glow = .6 + .4 * cos(6.2832 * (uv.x * .22 + uv.y * .3 + t * .035 + vec3(0., .33, .62)));
      float halo = (1. - sum.a) * exp(-max(near, 0.) * 26.) * mix(.42, .3, light);
      gl_FragColor = sum + vec4(glow * halo, halo);
    }`;
  const program = gl.createProgram();
  for (const [type, source] of [[gl.VERTEX_SHADER, vertex], [gl.FRAGMENT_SHADER, fragment]]) {
    const shader = gl.createShader(type);
    gl.shaderSource(shader, source); gl.compileShader(shader); gl.attachShader(program, shader);
  }
  gl.bindAttribLocation(program, 0, 'p');
  gl.linkProgram(program);
  if (!gl.getProgramParameter(program, gl.LINK_STATUS)) return;
  gl.useProgram(program);
  gl.bindBuffer(gl.ARRAY_BUFFER, gl.createBuffer());
  gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 3, -1, -1, 3]), gl.STATIC_DRAW);
  gl.enableVertexAttribArray(0);
  gl.vertexAttribPointer(0, 2, gl.FLOAT, false, 0, 0);
  const at = name => gl.getUniformLocation(program, name);
  const size = at('size'), lean = at('lean'), time = at('t'), light = at('light');
  const still = matchMedia('(prefers-reduced-motion: reduce)');
  let goal = [0, 0], now = [0, 0], visible = true, last = 0, slow = 0, queued = false;
  const frozen = () => still.matches || slow > 10;

  function draw(ms) {
    queued = false;
    if (ms - last < 32 && !frozen()) return next();   // about 30 frames a second is enough
    const gap = last ? ms - last : 0; last = ms;
    slow = gap > 100 ? slow + gap / 100 : 0;   // a second of slow frames in a row: stop animating
    const scale = 1.5, w = Math.round(canvas.clientWidth * scale), h = Math.round(canvas.clientHeight * scale);
    if (canvas.width !== w || canvas.height !== h) { canvas.width = w; canvas.height = h; gl.viewport(0, 0, w, h); }
    now = now.map((v, i) => v + (goal[i] - v) * .08);
    gl.uniform2f(size, w, h); gl.uniform2f(lean, now[0], now[1]);
    gl.uniform1f(time, still.matches ? 4 : ms / 1000 + 4);
    gl.uniform1f(light, document.body.dataset.mdColorScheme === 'default' ? 1 : 0);
    gl.drawArrays(gl.TRIANGLES, 0, 3);
    canvas.classList.add('holo--on');
    if (!frozen()) next();
  }
  function next() {
    if (!visible || document.hidden) last = 0;
    if (!queued && visible && !document.hidden) { queued = true; requestAnimationFrame(draw); }
  }
  addEventListener('pointermove', e => { goal = [(e.clientX / innerWidth - .5) * .7, (e.clientY / innerHeight - .5) * .5]; }, { passive: true });
  addEventListener('resize', next); document.addEventListener('visibilitychange', next); still.addEventListener('change', next);
  new MutationObserver(next).observe(document.body, { attributeFilter: ['data-md-color-scheme'] });
  new IntersectionObserver(e => { visible = e[0].isIntersecting; next(); }).observe(canvas);
  next();
})();
