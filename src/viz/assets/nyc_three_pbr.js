/* NYC Three.js PBR Architectural Engine — srcdoc-safe, zero-key by default.
   Requires global THREE (three.min.js). Falls back silently if WebGL missing.
*/
(function (global) {
  'use strict';
  if (typeof THREE === 'undefined') {
    global.NYCThreePBREngine = null;
    return;
  }

  const TYPOLOGY = {
    GlassCurtainWall: 'GlassCurtainWall',
    PreWarBrick: 'PreWarBrick',
    Brownstone: 'Brownstone',
    IndustrialLoft: 'IndustrialLoft',
    MidriseMasonry: 'MidriseMasonry',
  };

  function typologyForHeight(h) {
    if (h > 55) return TYPOLOGY.GlassCurtainWall;
    if (h >= 18) return TYPOLOGY.PreWarBrick;
    return TYPOLOGY.Brownstone;
  }

  function mapBlockTypology(t) {
    const key = String(t || '');
    if (key === 'modern_glass_tower' || key === 'GlassCurtainWall') return TYPOLOGY.GlassCurtainWall;
    if (key === 'prewar_brick' || key === 'PreWarBrick') return TYPOLOGY.PreWarBrick;
    if (key === 'brownstone_rowhouse' || key === 'Brownstone') return TYPOLOGY.Brownstone;
    if (key === 'industrial_loft' || key === 'IndustrialLoft') return TYPOLOGY.IndustrialLoft;
    if (key === 'midrise_masonry' || key === 'MidriseMasonry') return TYPOLOGY.MidriseMasonry;
    return TYPOLOGY.PreWarBrick;
  }

  /** GLSL rising floodwater: capillary ripples + Fresnel + shoreline foam meniscus */
  function buildFloodWaterShaderMaterial() {
    return new THREE.ShaderMaterial({
      transparent: true,
      side: THREE.DoubleSide,
      depthWrite: false,
      uniforms: {
        uTime: { value: 0 },
        uDepth: { value: 0.05 },
        uRain: { value: 0.0 },
        uColorDeep: { value: new THREE.Color(0x0c3a55) },
        uColorShallow: { value: new THREE.Color(0x3aa0c8) },
        uFoam: { value: new THREE.Color(0xdcefff) },
      },
      vertexShader: [
        'uniform float uTime;',
        'uniform float uDepth;',
        'uniform float uRain;',
        'varying vec2 vUv;',
        'varying float vFoam;',
        'varying vec3 vWorld;',
        'void main() {',
        '  vUv = uv;',
        '  vec3 p = position;',
        '  float rip = sin(p.x * 1.7 + uTime * 2.1) * 0.025;',
        '  rip += cos(p.y * 2.3 - uTime * 1.6) * 0.018;',
        '  rip += sin((p.x + p.y) * 3.1 + uTime * 3.4) * 0.01 * (0.4 + uRain);',
        '  p.z += rip * clamp(uDepth * 2.0, 0.2, 1.5);',
        '  float edge = abs(p.x) / 110.0;',
        '  vFoam = smoothstep(0.72, 1.0, edge) + smoothstep(0.0, 0.08, uDepth) * 0.15;',
        '  vec4 world = modelMatrix * vec4(p, 1.0);',
        '  vWorld = world.xyz;',
        '  gl_Position = projectionMatrix * viewMatrix * world;',
        '}',
      ].join('\n'),
      fragmentShader: [
        'uniform float uTime;',
        'uniform float uDepth;',
        'uniform float uRain;',
        'uniform vec3 uColorDeep;',
        'uniform vec3 uColorShallow;',
        'uniform vec3 uFoam;',
        'varying vec2 vUv;',
        'varying float vFoam;',
        'varying vec3 vWorld;',
        'void main() {',
        '  float fres = pow(1.0 - abs(normalize(cameraPosition - vWorld).y), 2.2);',
        '  vec3 col = mix(uColorShallow, uColorDeep, clamp(uDepth / 1.2, 0.0, 1.0));',
        '  col = mix(col, vec3(0.75, 0.88, 1.0), fres * 0.45);',
        '  float rainStreak = step(0.97, fract(vUv.x * 40.0 + uTime * 2.5 + vUv.y * 8.0)) * uRain;',
        '  col += vec3(rainStreak * 0.25);',
        '  float meniscus = smoothstep(0.55, 1.0, vFoam) * (0.55 + 0.45 * sin(uTime * 6.0 + vUv.y * 20.0));',
        '  col = mix(col, uFoam, meniscus);',
        '  float alpha = mix(0.55, 0.88, clamp(uDepth / 1.0, 0.0, 1.0));',
        '  gl_FragColor = vec4(col, alpha);',
        '}',
      ].join('\n'),
    });
  }

  function makeNoiseCanvas(size, paint) {
    const c = document.createElement('canvas');
    c.width = c.height = size;
    const ctx = c.getContext('2d');
    paint(ctx, size);
    return c;
  }

  function canvasTexture(canvas, repeatX, repeatY) {
    const tex = new THREE.CanvasTexture(canvas);
    tex.wrapS = tex.wrapT = THREE.RepeatWrapping;
    tex.repeat.set(repeatX || 1, repeatY || 1);
    tex.anisotropy = 8;
    if (THREE.sRGBEncoding !== undefined) tex.encoding = THREE.sRGBEncoding;
    return tex;
  }

  /** Procedural PBR texture sets — never flat neon flood colors. */
  function buildGlassCurtainWallMaps() {
    const albedo = makeNoiseCanvas(256, (ctx, s) => {
      ctx.fillStyle = '#1a2332';
      ctx.fillRect(0, 0, s, s);
      const cols = 6, rows = 10;
      const cw = s / cols, rh = s / rows;
      for (let i = 0; i < cols; i++) {
        for (let j = 0; j < rows; j++) {
          const x = i * cw + 2, y = j * rh + 2;
          const glow = 0.08 + Math.random() * 0.18;
          ctx.fillStyle = `rgba(255, ${210 + Math.random() * 30 | 0}, ${160 + Math.random() * 40 | 0}, ${glow})`;
          ctx.fillRect(x, y, cw - 4, rh - 4);
          ctx.strokeStyle = 'rgba(160,180,200,0.55)';
          ctx.lineWidth = 1.2;
          ctx.strokeRect(x - 1, y - 1, cw - 2, rh - 2);
        }
      }
      // Anodized aluminum mullions
      ctx.strokeStyle = 'rgba(180,195,210,0.7)';
      ctx.lineWidth = 2;
      for (let i = 0; i <= cols; i++) {
        ctx.beginPath(); ctx.moveTo(i * cw, 0); ctx.lineTo(i * cw, s); ctx.stroke();
      }
    });
    const rough = makeNoiseCanvas(256, (ctx, s) => {
      ctx.fillStyle = '#28';
      ctx.fillRect(0, 0, s, s);
      for (let i = 0; i < 40; i++) {
        ctx.fillStyle = `rgb(${30 + Math.random() * 40 | 0},${30 + Math.random() * 40 | 0},${30 + Math.random() * 40 | 0})`;
        ctx.fillRect(Math.random() * s, Math.random() * s, 8, 8);
      }
    });
    const bump = makeNoiseCanvas(256, (ctx, s) => {
      ctx.fillStyle = '#808080';
      ctx.fillRect(0, 0, s, s);
      for (let x = 0; x < s; x += 42) {
        ctx.fillStyle = '#a0a0a0';
        ctx.fillRect(x, 0, 2, s);
      }
    });
    const emissive = makeNoiseCanvas(256, (ctx, s) => {
      ctx.fillStyle = '#000';
      ctx.fillRect(0, 0, s, s);
      for (let i = 0; i < 28; i++) {
        ctx.fillStyle = `rgba(255,220,160,${0.15 + Math.random() * 0.45})`;
        ctx.fillRect(8 + Math.random() * (s - 24), 8 + Math.random() * (s - 24), 12 + Math.random() * 18, 8 + Math.random() * 10);
      }
    });
    return {
      map: canvasTexture(albedo, 2, 4),
      roughnessMap: canvasTexture(rough, 2, 4),
      bumpMap: canvasTexture(bump, 2, 4),
      emissiveMap: canvasTexture(emissive, 2, 4),
      roughness: 0.15,
      metalness: 0.85,
      color: 0x1a2332,
      emissive: 0xffd8a0,
      emissiveIntensity: 0.22,
    };
  }

  function buildPreWarBrickMaps() {
    const albedo = makeNoiseCanvas(256, (ctx, s) => {
      ctx.fillStyle = '#8b4a3a';
      ctx.fillRect(0, 0, s, s);
      const bw = 28, bh = 12;
      for (let y = 0, row = 0; y < s; y += bh, row++) {
        const off = (row % 2) * (bw / 2);
        for (let x = -bw; x < s + bw; x += bw) {
          const r = 130 + Math.random() * 40 | 0;
          const g = 55 + Math.random() * 30 | 0;
          const b = 40 + Math.random() * 25 | 0;
          ctx.fillStyle = `rgb(${r},${g},${b})`;
          ctx.fillRect(x + off + 1, y + 1, bw - 2, bh - 2);
        }
      }
      // Limestone belt / cornice
      ctx.fillStyle = '#c4b59a';
      ctx.fillRect(0, 0, s, 10);
      ctx.fillRect(0, s - 14, s, 14);
      // Recessed windows
      for (let i = 0; i < 4; i++) {
        for (let j = 0; j < 5; j++) {
          const x = 20 + i * 55, y = 28 + j * 40;
          ctx.fillStyle = '#1a1512';
          ctx.fillRect(x, y, 22, 28);
          ctx.fillStyle = '#a09078';
          ctx.fillRect(x - 1, y + 28, 24, 3); // sill
        }
      }
      // Ground-floor storefront glass
      ctx.fillStyle = 'rgba(40,60,80,0.85)';
      ctx.fillRect(8, s - 70, s - 16, 48);
      ctx.strokeStyle = 'rgba(200,210,220,0.5)';
      ctx.strokeRect(8, s - 70, s - 16, 48);
    });
    const rough = makeNoiseCanvas(256, (ctx, s) => {
      ctx.fillStyle = '#b0';
      ctx.fillRect(0, 0, s, s);
      for (let i = 0; i < 200; i++) {
        const v = 140 + Math.random() * 80 | 0;
        ctx.fillStyle = `rgb(${v},${v},${v})`;
        ctx.fillRect(Math.random() * s, Math.random() * s, 3, 3);
      }
    });
    const bump = makeNoiseCanvas(256, (ctx, s) => {
      ctx.fillStyle = '#888';
      ctx.fillRect(0, 0, s, s);
      for (let y = 0; y < s; y += 12) {
        ctx.fillStyle = '#777';
        ctx.fillRect(0, y, s, 1);
      }
    });
    return {
      map: canvasTexture(albedo, 2, 3),
      roughnessMap: canvasTexture(rough, 2, 3),
      bumpMap: canvasTexture(bump, 2, 3),
      roughness: 0.72,
      metalness: 0.05,
      color: 0x8b4a3a,
    };
  }

  function buildBrownstoneMaps() {
    const albedo = makeNoiseCanvas(256, (ctx, s) => {
      ctx.fillStyle = '#6b3f2a';
      ctx.fillRect(0, 0, s, s);
      for (let y = 0; y < s; y += 10) {
        for (let x = 0; x < s; x += 22) {
          const r = 95 + Math.random() * 35 | 0;
          const g = 55 + Math.random() * 25 | 0;
          const b = 35 + Math.random() * 20 | 0;
          ctx.fillStyle = `rgb(${r},${g},${b})`;
          ctx.fillRect(x + 1, y + 1, 20, 8);
        }
      }
      // Cornice
      ctx.fillStyle = '#4a2e1c';
      ctx.fillRect(0, 0, s, 12);
      // Windows
      for (let i = 0; i < 3; i++) {
        for (let j = 0; j < 4; j++) {
          ctx.fillStyle = '#120e0c';
          ctx.fillRect(30 + i * 70, 40 + j * 45, 28, 32);
        }
      }
      // Stoop suggestion
      ctx.fillStyle = '#5a3a28';
      ctx.fillRect(s / 2 - 18, s - 50, 36, 50);
      ctx.fillStyle = '#3a2418';
      for (let k = 0; k < 5; k++) ctx.fillRect(s / 2 - 18, s - 10 - k * 8, 36, 3);
    });
    const rough = makeNoiseCanvas(256, (ctx, s) => {
      ctx.fillStyle = '#c8';
      ctx.fillRect(0, 0, s, s);
    });
    const bump = makeNoiseCanvas(256, (ctx, s) => {
      ctx.fillStyle = '#909090';
      ctx.fillRect(0, 0, s, s);
      for (let i = 0; i < 300; i++) {
        const v = 100 + Math.random() * 60 | 0;
        ctx.fillStyle = `rgb(${v},${v},${v})`;
        ctx.fillRect(Math.random() * s, Math.random() * s, 2, 2);
      }
    });
    return {
      map: canvasTexture(albedo, 1.5, 2),
      roughnessMap: canvasTexture(rough, 1.5, 2),
      bumpMap: canvasTexture(bump, 1.5, 2),
      roughness: 0.78,
      metalness: 0.02,
      color: 0x6b3f2a,
    };
  }

  function buildWetAsphaltMaps() {
    const albedo = makeNoiseCanvas(256, (ctx, s) => {
      ctx.fillStyle = '#1c1e22';
      ctx.fillRect(0, 0, s, s);
      for (let i = 0; i < 800; i++) {
        const v = 20 + Math.random() * 35 | 0;
        ctx.fillStyle = `rgb(${v},${v},${v + 4})`;
        ctx.fillRect(Math.random() * s, Math.random() * s, 2, 2);
      }
    });
    const rough = makeNoiseCanvas(256, (ctx, s) => {
      ctx.fillStyle = '#40';
      ctx.fillRect(0, 0, s, s);
    });
    return {
      map: canvasTexture(albedo, 8, 8),
      roughnessMap: canvasTexture(rough, 8, 8),
      roughness: 0.25,
      metalness: 0.15,
      color: 0x1c1e22,
    };
  }

  function materialFromMaps(maps, extras) {
    const opts = Object.assign({
      map: maps.map,
      roughnessMap: maps.roughnessMap,
      bumpMap: maps.bumpMap,
      bumpScale: 0.04,
      roughness: maps.roughness,
      metalness: maps.metalness,
      color: maps.color,
    }, extras || {});
    if (maps.emissiveMap) {
      opts.emissiveMap = maps.emissiveMap;
      opts.emissive = maps.emissive || 0xffd8a0;
      opts.emissiveIntensity = maps.emissiveIntensity || 0.2;
    }
    return new THREE.MeshStandardMaterial(opts);
  }

  const NYCThreePBREngine = {
    ready: false,
    renderer: null,
    scene: null,
    camera: null,
    root: null,
    clock: null,
    waterMesh: null,
    buildingMeshes: [],
    streetGroup: null,
    matCache: {},
    show: null,
    streetView: false,
    diveAnim: null,
    keys: {},
    yaw: -0.6,
    pitch: 0.35,
    target: new THREE.Vector3(0, 0, 0),
    camRadius: 420,
    waterPhase: 0,
    originLon: -74.01,
    originLat: 40.68,
    metersPerDegLon: 85000,
    metersPerDegLat: 111000,

    lonLatToWorld(lon, lat, elev) {
      const x = (lon - this.originLon) * this.metersPerDegLon;
      const z = -(lat - this.originLat) * this.metersPerDegLat;
      return new THREE.Vector3(x, elev || 0, z);
    },

    ensureMaterials() {
      if (this.matCache.GlassCurtainWall) return;
      const glassMaps = buildGlassCurtainWallMaps();
      glassMaps.emissive = 0xffd8a0;
      this.matCache.GlassCurtainWall = materialFromMaps(glassMaps, { envMapIntensity: 1.2 });
      this.matCache.PreWarBrick = materialFromMaps(buildPreWarBrickMaps());
      this.matCache.Brownstone = materialFromMaps(buildBrownstoneMaps());
      this.matCache.IndustrialLoft = materialFromMaps(buildPreWarBrickMaps(), { color: 0x6a5a4a, roughness: 0.8 });
      this.matCache.MidriseMasonry = materialFromMaps(buildPreWarBrickMaps(), { color: 0x7a6a5c, roughness: 0.7 });
      const asphalt = buildWetAsphaltMaps();
      this.matCache.WetAsphalt = materialFromMaps(asphalt, { roughness: 0.25, metalness: 0.18 });
      this.matCache.GraniteCurb = new THREE.MeshStandardMaterial({ color: 0x8a8f96, roughness: 0.55, metalness: 0.05 });
      this.matCache.Sidewalk = new THREE.MeshStandardMaterial({ color: 0x9aa0a8, roughness: 0.85, metalness: 0.02 });
      this.matCache.WetBand = new THREE.MeshStandardMaterial({
        color: 0x1a2430, roughness: 0.35, metalness: 0.25, transparent: true, opacity: 0.82,
      });
      this.matCache.Waterline = new THREE.MeshBasicMaterial({ color: 0xa8d8ff, transparent: true, opacity: 0.85 });
      // Physically based rippling floodwater + GLSL foam meniscus shader
      this.matCache.RefractiveFloodWater = new THREE.MeshPhysicalMaterial({
        color: 0x1e5a7a,
        metalness: 0.0,
        roughness: 0.08,
        transmission: 0.55,
        thickness: 1.4,
        ior: 1.333,
        transparent: true,
        opacity: 0.72,
        side: THREE.DoubleSide,
        envMapIntensity: 1.4,
      });
      this.matCache.FloodWaterGLSL = buildFloodWaterShaderMaterial();
      this.matCache.Floodwall = new THREE.MeshStandardMaterial({ color: 0xb0b8c4, metalness: 0.55, roughness: 0.35 });
      this.matCache.Coaming = new THREE.MeshStandardMaterial({ color: 0x4b5563, metalness: 0.7, roughness: 0.3 });
      this.matCache.Bioswale = new THREE.MeshStandardMaterial({ color: 0x3f7a45, roughness: 0.9, metalness: 0.0 });
    },

    init(container, data, show) {
      this.show = show || (data && data.show) || {};
      this.data = data || {};
      const block = (data && data.block_scene) || null;
      const cam = (data && data.camera) || {};
      this.originLon = (block && block.origin && block.origin.lon) || (cam.center && cam.center[0]) || -74.01;
      this.originLat = (block && block.origin && block.origin.lat) || (cam.center && cam.center[1]) || 40.68;
      this.metersPerDegLon = 111000 * Math.cos(this.originLat * Math.PI / 180);
      this.ensureMaterials();

      const canvas = document.getElementById('three-canvas');
      if (!canvas) return false;
      let renderer;
      try {
        renderer = new THREE.WebGLRenderer({
          canvas: canvas,
          antialias: true,
          alpha: true,
          powerPreference: 'high-performance',
        });
      } catch (e) {
        return false;
      }
      renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
      renderer.shadowMap.enabled = true;
      renderer.shadowMap.type = THREE.PCFSoftShadowMap;
      renderer.toneMapping = THREE.ACESFilmicToneMapping;
      renderer.toneMappingExposure = 1.15;
      if (THREE.sRGBEncoding !== undefined) renderer.outputEncoding = THREE.sRGBEncoding;
      this.renderer = renderer;

      this.scene = new THREE.Scene();
      this.scene.background = new THREE.Color(0x0b0f17);
      this.scene.fog = new THREE.FogExp2(0x0b1220, 0.0024);

      const w = container.clientWidth || 960;
      const h = container.clientHeight || 720;
      this.camera = new THREE.PerspectiveCamera(55, w / h, 0.2, 2000);
      this.camRadius = 28;
      this.streetView = true;
      this.orbitTarget = new THREE.Vector3(0, 1.2, -8);
      this.orbitYaw = 0.15;
      this.orbitPitch = 0.12;
      this.orbitRadius = 26;
      this.orbitVel = { yaw: 0, pitch: 0, radius: 0 };
      this.OrbitControls = true; // damped spherical orbit (no WASD traps)
      this.setStreetCameraPreset('eye');

      // Late-afternoon overcast storm daylight — never pitch-black walls
      this.scene.background = new THREE.Color(0x64748b);
      this.scene.fog = new THREE.FogExp2(0x94a3b8, 0.00105);
      // Sky dome gradient #475569 → #94a3b8
      const skyGeo = new THREE.SphereGeometry(900, 24, 16);
      const skyMat = new THREE.ShaderMaterial({
        side: THREE.BackSide,
        uniforms: {
          topColor: { value: new THREE.Color(0x475569) },
          bottomColor: { value: new THREE.Color(0x94a3b8) },
        },
        vertexShader: 'varying vec3 vW; void main(){ vW=normalize((modelMatrix*vec4(position,1.0)).xyz); gl_Position=projectionMatrix*modelViewMatrix*vec4(position,1.0); }',
        fragmentShader: 'uniform vec3 topColor; uniform vec3 bottomColor; varying vec3 vW; void main(){ float h=clamp(vW.y*0.5+0.5,0.0,1.0); gl_FragColor=vec4(mix(bottomColor,topColor,h),1.0); }',
      });
      this.scene.add(new THREE.Mesh(skyGeo, skyMat));
      const hemi = new THREE.HemisphereLight(0x93c5fd, 0x334155, 1.35);
      this.scene.add(hemi);
      const sun = new THREE.DirectionalLight(0xffe7c2, 1.25);
      sun.position.set(45, 85, 35);
      sun.castShadow = true;
      sun.shadow.mapSize.set(2048, 2048);
      sun.shadow.camera.near = 1;
      sun.shadow.camera.far = 250;
      sun.shadow.camera.left = -80;
      sun.shadow.camera.right = 80;
      sun.shadow.camera.top = 80;
      sun.shadow.camera.bottom = -80;
      this.scene.add(sun);
      const fill = new THREE.DirectionalLight(0xcbd5e1, 0.7);
      fill.position.set(-40, 40, -20);
      this.scene.add(fill);
      const ambient = new THREE.AmbientLight(0xb8c4d4, 0.45);
      this.scene.add(ambient);

      this.root = new THREE.Group();
      this.scene.add(this.root);
      this.clock = new THREE.Clock();
      this.interventionGroup = new THREE.Group();
      this.root.add(this.interventionGroup);

      if (block) this.loadBlockScene(block);
      else {
        this.buildStreetCanyon();
        this.buildBuildings(data);
        this.buildWater();
        this.buildCriticalIcons(data);
      }
      this.resize(container);
      this.bindInput(canvas);
      this.ready = true;
      this.animate();
      return true;
    },

    clearRootContent() {
      if (!this.root) return;
      const keep = this.interventionGroup;
      while (this.root.children.length) {
        const c = this.root.children[0];
        this.root.remove(c);
        if (c !== keep) {
          c.traverse((o) => {
            if (o.geometry) o.geometry.dispose();
          });
        }
      }
      this.interventionGroup = new THREE.Group();
      this.root.add(this.interventionGroup);
      this.buildingMeshes = [];
      this.streetGroup = null;
      this.waterMesh = null;
      this.waterShader = null;
    },

    loadBlockScene(block) {
      if (!block || !this.root) return;
      this.block = block;
      this.originLon = block.origin.lon;
      this.originLat = block.origin.lat;
      this.metersPerDegLon = 111000 * Math.cos(this.originLat * Math.PI / 180);
      this.clearRootContent();
      const street = block.street || {};
      const roadW = street.road_width_m || 12;
      const walkW = street.sidewalk_width_m || 3.5;
      const bearing = (street.bearing_deg || 0) * Math.PI / 180;
      this.streetGroup = new THREE.Group();
      this.streetGroup.rotation.y = -bearing;

      const road = new THREE.Mesh(new THREE.PlaneGeometry(roadW, 220), this.matCache.WetAsphalt);
      road.rotation.x = -Math.PI / 2;
      road.receiveShadow = true;
      this.streetGroup.add(road);
      const yellowMat = new THREE.MeshBasicMaterial({ color: 0xd4a017 });
      for (const s of [-1, 1]) {
        const line = new THREE.Mesh(new THREE.PlaneGeometry(0.15, 210), yellowMat);
        line.rotation.x = -Math.PI / 2;
        line.position.set(s * 0.2, 0.02, 0);
        this.streetGroup.add(line);
      }
      const curbX = roadW / 2;
      for (const x of [-curbX, curbX]) {
        const curb = new THREE.Mesh(new THREE.BoxGeometry(0.35, 0.15, 220), this.matCache.GraniteCurb);
        curb.position.set(x, 0.075, 0);
        this.streetGroup.add(curb);
      }
      for (const x of [-(curbX + walkW / 2 + 0.2), curbX + walkW / 2 + 0.2]) {
        const walk = new THREE.Mesh(new THREE.PlaneGeometry(walkW, 220), this.matCache.Sidewalk);
        walk.rotation.x = -Math.PI / 2;
        walk.position.set(x, 0.16, 0);
        walk.receiveShadow = true;
        this.streetGroup.add(walk);
      }
      // Crosswalks, lights, trees (street-only hyper-real detail)
      const whiteMat = new THREE.MeshBasicMaterial({ color: 0xe8eef5 });
      for (const z of [-40, 40]) {
        for (let i = -Math.floor(roadW / 2); i <= Math.floor(roadW / 2); i++) {
          const bar = new THREE.Mesh(new THREE.PlaneGeometry(0.9, 0.45), whiteMat);
          bar.rotation.x = -Math.PI / 2;
          bar.position.set(i * 1.1, 0.03, z);
          this.streetGroup.add(bar);
        }
      }
      for (let z = -90; z <= 90; z += 35) {
        for (const side of [-1, 1]) {
          const pole = new THREE.Mesh(
            new THREE.CylinderGeometry(0.1, 0.14, 8.2, 8),
            new THREE.MeshStandardMaterial({ color: 0x2a2e35, metalness: 0.7, roughness: 0.35 })
          );
          pole.position.set(side * (curbX + 0.8), 4.1, z);
          this.streetGroup.add(pole);
          const lamp = new THREE.PointLight(0xffc58a, 0.9, 36, 2);
          lamp.position.set(side * (curbX + 0.2), 7.6, z);
          this.streetGroup.add(lamp);
          const trunk = new THREE.Mesh(
            new THREE.CylinderGeometry(0.16, 0.22, 3.0, 6),
            new THREE.MeshStandardMaterial({ color: 0x4a3424, roughness: 0.9 })
          );
          trunk.position.set(side * (curbX + walkW * 0.55), 1.66, z + 12);
          this.streetGroup.add(trunk);
          const canopy = new THREE.Mesh(
            new THREE.SphereGeometry(2.0, 8, 8),
            new THREE.MeshStandardMaterial({ color: 0x2d5a3a, roughness: 0.85 })
          );
          canopy.position.set(trunk.position.x, 4.3, trunk.position.z);
          this.streetGroup.add(canopy);
          // Parked cars
          const car = new THREE.Mesh(
            new THREE.BoxGeometry(2.2, 1.1, 4.4),
            new THREE.MeshStandardMaterial({ color: side > 0 ? 0x334155 : 0x1e293b, metalness: 0.4, roughness: 0.45 })
          );
          car.position.set(side * (curbX - 1.6), 0.7, z + 6);
          this.streetGroup.add(car);
        }
      }
      this.root.add(this.streetGroup);

      // Real polygon footprints extruded
      (block.buildings || []).forEach((b) => {
        const typ = mapBlockTypology(b.typology);
        const matKey = typ === TYPOLOGY.IndustrialLoft ? 'IndustrialLoft'
          : (typ === TYPOLOGY.MidriseMasonry ? 'MidriseMasonry'
            : (typ === TYPOLOGY.GlassCurtainWall ? 'GlassCurtainWall'
              : (typ === TYPOLOGY.Brownstone ? 'Brownstone' : 'PreWarBrick')));
        const mat = (this.matCache[matKey] || this.matCache.PreWarBrick).clone();
        const ring = b.footprint_local_m || [];
        if (ring.length < 3) return;
        const shape = new THREE.Shape();
        ring.forEach((p, i) => {
          if (i === 0) shape.moveTo(p[0], -p[1]);
          else shape.lineTo(p[0], -p[1]);
        });
        const roof = Math.max(4, +(b.height_roof_m || 12));
        const geo = new THREE.ExtrudeGeometry(shape, { depth: roof, bevelEnabled: false });
        geo.rotateX(-Math.PI / 2);
        const mesh = new THREE.Mesh(geo, mat);
        mesh.castShadow = true;
        mesh.receiveShadow = true;
        mesh.userData = {
          kind: 'building',
          typology: typ,
          heightroof: roof,
          props: { id: b.bin, name: b.name, damage_usd: Math.round((b.hmax_m || 0) * 85000) },
          peak: +(b.hmax_m || 0),
          depthHourly: b.depth_hourly_m || [],
          wetBand: null,
          waterline: null,
        };
        // Wet-masonry high-water stain band
        const bbox = new THREE.Box3().setFromObject(mesh);
        const size = new THREE.Vector3();
        bbox.getSize(size);
        const wet = new THREE.Mesh(
          new THREE.BoxGeometry(Math.max(size.x, 1) * 1.02, 0.05, Math.max(size.z, 1) * 1.02),
          this.matCache.WetBand.clone()
        );
        wet.position.y = 0.025;
        wet.visible = false;
        mesh.add(wet);
        mesh.userData.wetBand = wet;
        const wl = new THREE.Mesh(
          new THREE.RingGeometry(Math.max(size.x, size.z) * 0.4, Math.max(size.x, size.z) * 0.42, 24),
          this.matCache.Waterline.clone()
        );
        wl.rotation.x = -Math.PI / 2;
        wl.visible = false;
        mesh.add(wl);
        mesh.userData.waterline = wl;
        if (typ === TYPOLOGY.Brownstone) {
          const stoop = new THREE.Mesh(new THREE.BoxGeometry(2.2, 1.1, 2.8), mat.clone());
          stoop.position.set(0, 0.55, size.z * 0.5 + 1.2);
          mesh.add(stoop);
        }
        this.root.add(mesh);
        this.buildingMeshes.push(mesh);
      });

      // Real infrastructure at local dx,dz
      (block.infrastructure || []).forEach((n) => {
        const g = new THREE.Group();
        const color = n.kind === 'subway' ? 0x38bdf8 : (n.kind === 'bioswale' ? 0x22c55e : (n.kind === 'floodnet' ? 0x34d399 : 0xfb7185));
        if (n.kind === 'subway') {
          const kiosk = new THREE.Mesh(new THREE.BoxGeometry(3.6, 2.2, 2.8), new THREE.MeshStandardMaterial({ color: 0x2f3540, metalness: 0.4, roughness: 0.45 }));
          kiosk.position.y = 1.1;
          g.add(kiosk);
          const globe = new THREE.Mesh(new THREE.SphereGeometry(0.32, 12, 12), new THREE.MeshStandardMaterial({ color: 0x22c55e, emissive: 0x14532d, emissiveIntensity: 0.55 }));
          globe.position.y = 2.8;
          g.add(globe);
        } else if (n.kind === 'bioswale') {
          const bed = new THREE.Mesh(new THREE.BoxGeometry(3.5, 0.4, 1.4), this.matCache.Bioswale);
          bed.position.y = 0.2;
          g.add(bed);
        } else {
          const stem = new THREE.Mesh(new THREE.CylinderGeometry(0.08, 0.08, 3.5, 6), new THREE.MeshStandardMaterial({ color: color }));
          stem.position.y = 1.75;
          g.add(stem);
          const head = new THREE.Mesh(new THREE.SphereGeometry(0.45, 10, 10), new THREE.MeshStandardMaterial({ color: color, emissive: color, emissiveIntensity: 0.3 }));
          head.position.y = 3.7;
          g.add(head);
        }
        g.position.set(n.dx || 0, 0, n.dz || 0);
        g.userData = { kind: n.kind, name: n.name };
        this.root.add(g);
      });

      this.buildGLSLWater(roadW);
      this.updateStreetTelemetry(block);
      this.streetView = true;
      this.ensureDepthRuler();
      this.setStreetCameraPreset('eye');
    },

    ensureDepthRuler() {
      if (this.depthRuler) return;
      const group = new THREE.Group();
      group.name = 'depth-ruler';
      const post = new THREE.Mesh(
        new THREE.BoxGeometry(0.08, 1.55, 0.08),
        new THREE.MeshStandardMaterial({ color: 0xe2e8f0, metalness: 0.2, roughness: 0.4 })
      );
      post.position.set(7.2, 0.78, 6);
      group.add(post);
      for (let i = 0; i <= 6; i++) {
        const tick = new THREE.Mesh(
          new THREE.BoxGeometry(0.35, 0.03, 0.03),
          new THREE.MeshStandardMaterial({ color: i % 2 ? 0xf87171 : 0xf8fafc })
        );
        tick.position.set(7.35, i * 0.25, 6);
        group.add(tick);
      }
      const floatMark = new THREE.Mesh(
        new THREE.SphereGeometry(0.09, 10, 10),
        new THREE.MeshStandardMaterial({ color: 0x38bdf8, emissive: 0x0284c7, emissiveIntensity: 0.5 })
      );
      floatMark.position.set(7.45, 0.05, 6);
      group.add(floatMark);
      this.depthRulerMark = floatMark;
      this.depthRuler = group;
      this.root.add(group);
    },

    setStreetCameraPreset(name) {
      // Damped OrbitControls presets centered on the clicked block intersection
      const presets = {
        eye: { yaw: 0.0, pitch: 0.06, radius: 22, target: [0, 1.7, -6], label: 'Eye-Level Curb' },
        overview: { yaw: 0.55, pitch: 0.55, radius: 42, target: [0, 2.5, -10], label: 'Intersection Overview' },
        stoop: { yaw: -0.85, pitch: 0.18, radius: 14, target: [-16, 1.4, -36], label: 'Subway / Stoop Close-Up' },
      };
      const p = presets[name] || presets.eye;
      this.streetCamPreset = name;
      this.orbitYaw = p.yaw;
      this.orbitPitch = p.pitch;
      this.orbitRadius = p.radius;
      this.orbitTarget.set(p.target[0], p.target[1], p.target[2]);
      this.orbitVel = { yaw: 0, pitch: 0, radius: 0 };
      this.applyOrbitCamera(true);
      const lbl = document.getElementById('view-mode-label');
      if (lbl) lbl.textContent = 'Camera: ' + p.label;
      document.querySelectorAll('#street-cam-presets button').forEach((b) => {
        b.classList.toggle('active', b.dataset.preset === name);
      });
    },

    applyOrbitCamera(snap) {
      if (!this.camera || !this.orbitTarget) return;
      const y = this.orbitYaw;
      const p = Math.max(0.02, Math.min(1.35, this.orbitPitch));
      const r = Math.max(6, Math.min(80, this.orbitRadius));
      const x = this.orbitTarget.x + Math.sin(y) * Math.cos(p) * r;
      const yy = this.orbitTarget.y + Math.sin(p) * r;
      const z = this.orbitTarget.z + Math.cos(y) * Math.cos(p) * r;
      if (snap) {
        this.camera.position.set(x, Math.max(1.4, yy), z);
      } else {
        this.camera.position.lerp(new THREE.Vector3(x, Math.max(1.4, yy), z), 0.18);
      }
      this.camera.lookAt(this.orbitTarget);
    },

    buildGLSLWater(roadW) {
      const geo = new THREE.PlaneGeometry(roadW + 6, 220, 96, 160);
      this.waterShader = this.matCache.FloodWaterGLSL.clone();
      this.waterMesh = new THREE.Mesh(geo, this.waterShader);
      this.waterMesh.rotation.x = -Math.PI / 2;
      this.waterMesh.position.y = 0.04;
      this.waterMesh.renderOrder = 3;
      // Also keep MeshPhysicalMaterial water twin for Fresnel body
      const body = new THREE.Mesh(
        new THREE.PlaneGeometry(roadW + 4, 210, 32, 64),
        this.matCache.RefractiveFloodWater.clone()
      );
      body.rotation.x = -Math.PI / 2;
      body.position.y = 0.03;
      body.renderOrder = 2;
      this.waterBody = body;
      this.root.add(body);
      this.root.add(this.waterMesh);
    },

    updateStreetTelemetry(block) {
      const badge = document.getElementById('street-telemetry');
      if (!badge || !block) return;
      const h = +(block.telemetry && block.telemetry.water_depth_m != null ? block.telemetry.water_depth_m : block.center_hmax_m || 0);
      const status = (block.telemetry && block.telemetry.status) || 'Dry curb';
      badge.style.display = 'block';
      badge.innerHTML = '<strong>' + (block.address || 'Street Block') + '</strong>'
        + '<br/>Curb Height: 0.15m · Water Depth: ' + h.toFixed(2) + 'm (' + (h * 3.28084).toFixed(1) + ' ft)'
        + '<br/>Status: ' + status;
    },

    placeIntervention(kind) {
      if (!this.interventionGroup) return;
      const curb = ((this.block && this.block.street && this.block.street.road_width_m) || 12) / 2;
      if (kind === 'Reset_Street' || kind === 'reset') {
        while (this.interventionGroup.children.length) this.interventionGroup.remove(this.interventionGroup.children[0]);
        this.diversionFactor = 1.0;
        return;
      }
      if (kind === 'Deploy_1_5m_Floodwall' || kind.indexOf('Floodwall') >= 0) {
        const wall = new THREE.Mesh(new THREE.BoxGeometry(14, 1.5, 0.35), this.matCache.Floodwall);
        wall.position.set(0, 0.75, -8);
        wall.castShadow = true;
        this.interventionGroup.add(wall);
        this.diversionFactor = 0.55;
      } else if (kind.indexOf('Coaming') >= 0) {
        const gate = new THREE.Mesh(new THREE.BoxGeometry(3.8, 1.2, 0.25), this.matCache.Coaming);
        gate.position.set(-curb, 0.6, -36);
        this.interventionGroup.add(gate);
        this.diversionFactor = Math.min(this.diversionFactor || 1, 0.7);
      } else if (kind.indexOf('Bioswale') >= 0) {
        for (let i = 0; i < 4; i++) {
          const bed = new THREE.Mesh(new THREE.BoxGeometry(3.2, 0.45, 1.2), this.matCache.Bioswale);
          bed.position.set(curb + 1.5, 0.22, -20 + i * 12);
          this.interventionGroup.add(bed);
        }
        this.diversionFactor = Math.min(this.diversionFactor || 1, 0.8);
      }
    },

    buildStreetCanyon() {
      this.streetGroup = new THREE.Group();
      // Wet asphalt roadway
      const road = new THREE.Mesh(new THREE.PlaneGeometry(220, 900), this.matCache.WetAsphalt);
      road.rotation.x = -Math.PI / 2;
      road.receiveShadow = true;
      this.streetGroup.add(road);

      // Double-yellow centerline
      const yellowMat = new THREE.MeshBasicMaterial({ color: 0xd4a017 });
      for (let i = -1; i <= 1; i += 2) {
        const line = new THREE.Mesh(new THREE.PlaneGeometry(0.18, 880), yellowMat);
        line.rotation.x = -Math.PI / 2;
        line.position.set(i * 0.22, 0.02, 0);
        this.streetGroup.add(line);
      }
      // Dashed white lane markings
      const whiteMat = new THREE.MeshBasicMaterial({ color: 0xe8eef5 });
      for (let z = -420; z < 420; z += 18) {
        for (const x of [-6.5, 6.5]) {
          const dash = new THREE.Mesh(new THREE.PlaneGeometry(0.16, 6), whiteMat);
          dash.rotation.x = -Math.PI / 2;
          dash.position.set(x, 0.025, z);
          this.streetGroup.add(dash);
        }
      }
      // Raised granite curbs 0.15m
      for (const x of [-11, 11]) {
        const curb = new THREE.Mesh(new THREE.BoxGeometry(0.35, 0.15, 900), this.matCache.GraniteCurb);
        curb.position.set(x, 0.075, 0);
        curb.castShadow = true;
        this.streetGroup.add(curb);
      }
      // Concrete sidewalk slabs
      for (const x of [-16, 16]) {
        const walk = new THREE.Mesh(new THREE.PlaneGeometry(8, 900), this.matCache.Sidewalk);
        walk.rotation.x = -Math.PI / 2;
        walk.position.set(x, 0.16, 0);
        walk.receiveShadow = true;
        this.streetGroup.add(walk);
      }
      // Crosswalks
      for (const z of [-80, 120, 280]) {
        for (let i = -8; i <= 8; i++) {
          const bar = new THREE.Mesh(new THREE.PlaneGeometry(1.1, 0.55), whiteMat);
          bar.rotation.x = -Math.PI / 2;
          bar.position.set(i * 1.35, 0.03, z);
          this.streetGroup.add(bar);
        }
      }
      // NYC cobra-head streetlights
      for (let z = -360; z <= 360; z += 55) {
        for (const side of [-1, 1]) {
          const pole = new THREE.Mesh(
            new THREE.CylinderGeometry(0.12, 0.16, 8.5, 8),
            new THREE.MeshStandardMaterial({ color: 0x2a2e35, metalness: 0.7, roughness: 0.35 })
          );
          pole.position.set(side * 12.2, 4.25, z);
          pole.castShadow = true;
          this.streetGroup.add(pole);
          const arm = new THREE.Mesh(
            new THREE.BoxGeometry(2.4, 0.12, 0.12),
            new THREE.MeshStandardMaterial({ color: 0x2a2e35, metalness: 0.7, roughness: 0.35 })
          );
          arm.position.set(side * 11.0, 8.2, z);
          this.streetGroup.add(arm);
          const lamp = new THREE.PointLight(0xffc58a, 0.85, 42, 2);
          lamp.position.set(side * 10.2, 7.8, z);
          this.streetGroup.add(lamp);
          const bulb = new THREE.Mesh(
            new THREE.SphereGeometry(0.25, 8, 8),
            new THREE.MeshBasicMaterial({ color: 0xffd9a0 })
          );
          bulb.position.copy(lamp.position);
          this.streetGroup.add(bulb);
        }
      }
      // Street trees
      for (let z = -320; z <= 320; z += 40) {
        for (const side of [-1, 1]) {
          const trunk = new THREE.Mesh(
            new THREE.CylinderGeometry(0.18, 0.25, 3.2, 6),
            new THREE.MeshStandardMaterial({ color: 0x4a3424, roughness: 0.9 })
          );
          trunk.position.set(side * 14.5, 1.6 + 0.16, z + (side > 0 ? 12 : 0));
          this.streetGroup.add(trunk);
          const canopy = new THREE.Mesh(
            new THREE.SphereGeometry(2.2, 8, 8),
            new THREE.MeshStandardMaterial({ color: 0x2d5a3a, roughness: 0.85 })
          );
          canopy.position.set(trunk.position.x, 4.6, trunk.position.z);
          this.streetGroup.add(canopy);
        }
      }
      // MTA Subway entrance stairwell with green globe
      const stairGroup = new THREE.Group();
      const kiosk = new THREE.Mesh(
        new THREE.BoxGeometry(4.2, 2.4, 3.2),
        new THREE.MeshStandardMaterial({ color: 0x2f3540, metalness: 0.4, roughness: 0.45 })
      );
      kiosk.position.set(-18, 1.36, -40);
      stairGroup.add(kiosk);
      for (let i = 0; i < 8; i++) {
        const step = new THREE.Mesh(
          new THREE.BoxGeometry(3.6, 0.18, 0.45),
          new THREE.MeshStandardMaterial({ color: 0x5a6068, metalness: 0.2, roughness: 0.6 })
        );
        step.position.set(-18, 0.2 + i * 0.18, -38.5 + i * 0.4);
        stairGroup.add(step);
      }
      const railMat = new THREE.MeshStandardMaterial({ color: 0xb0b6be, metalness: 0.85, roughness: 0.3 });
      for (const dx of [-1.7, 1.7]) {
        const rail = new THREE.Mesh(new THREE.BoxGeometry(0.08, 1.1, 3.5), railMat);
        rail.position.set(-18 + dx, 1.0, -39);
        stairGroup.add(rail);
      }
      const globe = new THREE.Mesh(
        new THREE.SphereGeometry(0.35, 16, 16),
        new THREE.MeshStandardMaterial({ color: 0x22c55e, emissive: 0x14532d, emissiveIntensity: 0.6, roughness: 0.25 })
      );
      globe.position.set(-18, 3.1, -40);
      stairGroup.add(globe);
      const globeLight = new THREE.PointLight(0x4ade80, 0.6, 18);
      globeLight.position.copy(globe.position);
      stairGroup.add(globeLight);
      this.streetGroup.add(stairGroup);

      this.root.add(this.streetGroup);
    },

    buildBuildings(data) {
      this.buildingMeshes = [];
      const feats = ((data && data.buildings) || {}).features || [];
      const maxN = Math.min(feats.length, 420);
      const items = feats.slice(0, maxN).map((f) => {
        const ring = (((f.geometry || {}).coordinates) || [[]])[0] || [];
        if (!ring.length) return null;
        const lon = ring.reduce((s, c) => s + c[0], 0) / ring.length;
        const lat = ring.reduce((s, c) => s + c[1], 0) / ring.length;
        const roof = Math.max(6, +(f.properties.heightroof || 12));
        return { f, lon, lat, roof, ring };
      }).filter(Boolean);

      items.forEach(({ f, lon, lat, roof }) => {
        const typ = typologyForHeight(roof);
        const mat = this.matCache[typ].clone();
        // Footprint size from height typology
        const footprintW = typ === TYPOLOGY.GlassCurtainWall ? 18 + Math.min(28, roof * 0.08)
          : (typ === TYPOLOGY.PreWarBrick ? 12 + Math.min(10, roof * 0.06) : 7 + Math.random() * 3);
        const footprintD = footprintW * (0.55 + Math.random() * 0.35);
        const geo = new THREE.BoxGeometry(footprintW, roof, footprintD);
        // Shift so base sits on ground
        geo.translate(0, roof / 2, 0);
        const mesh = new THREE.Mesh(geo, mat);
        const pos = this.lonLatToWorld(lon, lat, 0);
        // Keep neighborhood fabric near street canyon for demo density
        const dx = ((lon - this.originLon) * this.metersPerDegLon);
        const dz = -((lat - this.originLat) * this.metersPerDegLat);
        mesh.position.set(
          Math.max(-160, Math.min(160, dx * 0.35 + (Math.random() - 0.5) * 8)),
          0,
          Math.max(-420, Math.min(420, dz * 0.35 + (Math.random() - 0.5) * 8))
        );
        // Push off road centerline
        if (Math.abs(mesh.position.x) < 14) mesh.position.x = (mesh.position.x < 0 ? -1 : 1) * (16 + footprintW * 0.5);
        mesh.castShadow = true;
        mesh.receiveShadow = true;
        mesh.userData = {
          kind: 'building',
          typology: typ,
          heightroof: roof,
          props: f.properties || {},
          peak: +(f.properties.peak_hmax_m || f.properties.hmax_m || 0),
          wetBand: null,
          waterline: null,
        };

        // Tiered setbacks / HVAC penthouse for glass towers
        if (typ === TYPOLOGY.GlassCurtainWall && roof > 70) {
          const setback = new THREE.Mesh(
            new THREE.BoxGeometry(footprintW * 0.72, Math.min(18, roof * 0.12), footprintD * 0.72),
            mat
          );
          setback.position.y = roof + Math.min(9, roof * 0.06);
          mesh.add(setback);
          const hvac = new THREE.Mesh(
            new THREE.BoxGeometry(footprintW * 0.28, 3.2, footprintD * 0.28),
            new THREE.MeshStandardMaterial({ color: 0x6a7380, metalness: 0.55, roughness: 0.4 })
          );
          hvac.position.y = roof + Math.min(18, roof * 0.12) + 2;
          mesh.add(hvac);
        }
        // Brownstone stoop
        if (typ === TYPOLOGY.Brownstone) {
          const stoop = new THREE.Mesh(
            new THREE.BoxGeometry(2.4, 1.2, 3.2),
            this.matCache.Brownstone.clone()
          );
          stoop.position.set(0, 0.6, footprintD * 0.5 + 1.4);
          mesh.add(stoop);
        }

        // Wet-masonry high-water band + waterline datum ring (updated each hour)
        const wetGeo = new THREE.BoxGeometry(footprintW * 1.02, 0.05, footprintD * 1.02);
        wetGeo.translate(0, 0.025, 0);
        const wetBand = new THREE.Mesh(wetGeo, this.matCache.WetBand.clone());
        wetBand.visible = false;
        mesh.add(wetBand);
        mesh.userData.wetBand = wetBand;

        const ringGeo = new THREE.RingGeometry(Math.max(footprintW, footprintD) * 0.55, Math.max(footprintW, footprintD) * 0.58, 32);
        const waterline = new THREE.Mesh(ringGeo, this.matCache.Waterline.clone());
        waterline.rotation.x = -Math.PI / 2;
        waterline.visible = false;
        mesh.add(waterline);
        mesh.userData.waterline = waterline;

        this.root.add(mesh);
        this.buildingMeshes.push(mesh);
      });
    },

    buildWater() {
      const geo = new THREE.PlaneGeometry(240, 920, 64, 128);
      // Procedural ripple normals via canvas
      const nCanvas = makeNoiseCanvas(256, (ctx, s) => {
        ctx.fillStyle = '#8080ff';
        ctx.fillRect(0, 0, s, s);
        for (let i = 0; i < 120; i++) {
          const x = Math.random() * s, y = Math.random() * s;
          const g = ctx.createRadialGradient(x, y, 1, x, y, 18);
          g.addColorStop(0, 'rgba(180,180,255,0.9)');
          g.addColorStop(1, 'rgba(128,128,255,0)');
          ctx.fillStyle = g;
          ctx.beginPath(); ctx.arc(x, y, 18, 0, Math.PI * 2); ctx.fill();
        }
      });
      const nTex = canvasTexture(nCanvas, 6, 18);
      const mat = this.matCache.RefractiveFloodWater.clone();
      mat.normalMap = nTex;
      mat.normalScale = new THREE.Vector2(0.35, 0.35);
      this.waterMesh = new THREE.Mesh(geo, mat);
      this.waterMesh.rotation.x = -Math.PI / 2;
      this.waterMesh.position.y = 0.02;
      this.waterMesh.renderOrder = 2;
      this.root.add(this.waterMesh);
    },

    buildCriticalIcons(data) {
      const addBeacon = (lon, lat, color, label) => {
        const g = new THREE.Group();
        const stem = new THREE.Mesh(
          new THREE.CylinderGeometry(0.08, 0.08, 4.5, 6),
          new THREE.MeshStandardMaterial({ color: color, metalness: 0.4, roughness: 0.4 })
        );
        stem.position.y = 2.25;
        g.add(stem);
        const head = new THREE.Mesh(
          new THREE.SphereGeometry(0.55, 12, 12),
          new THREE.MeshStandardMaterial({ color: color, emissive: color, emissiveIntensity: 0.35 })
        );
        head.position.y = 4.8;
        g.add(head);
        const dx = (lon - this.originLon) * this.metersPerDegLon * 0.35;
        const dz = -(lat - this.originLat) * this.metersPerDegLat * 0.35;
        g.position.set(Math.max(-150, Math.min(150, dx)), 0, Math.max(-400, Math.min(400, dz)));
        g.userData = { kind: label };
        this.root.add(g);
      };
      (((data && data.subway) || {}).features || []).slice(0, 40).forEach((f) => {
        const c = f.geometry.coordinates;
        addBeacon(c[0], c[1], f.properties.compromised ? 0x38bdf8 : 0x94a3b8, 'MTA Subway');
      });
      (((data && data.critical) || {}).features || []).slice(0, 40).forEach((f) => {
        const c = f.geometry.coordinates;
        addBeacon(c[0], c[1], 0xfb7185, 'Critical');
      });
    },

    updateFlood(hour, hourScales, giMode) {
      const peakScale = Math.max.apply(null, (hourScales || [1]).concat([1e-6]));
      const scale = (hourScales && hourScales[hour]) || 1;
      const ratio = scale / peakScale;
      const divert = (this.diversionFactor != null) ? this.diversionFactor : 1.0;
      // Water rises: gutter → sidewalk → stoop (damped behind interventions)
      let waterH = Math.max(0.02, Math.min(2.8, 0.05 + ratio * 1.65 * (giMode ? 0.72 : 1) * divert));
      if (this.block && this.block.depth_hourly_m && this.block.depth_hourly_m[hour] != null) {
        waterH = Math.max(0.02, Math.min(2.8, this.block.depth_hourly_m[hour] * divert));
      }
      const rain = (typeof DATA !== 'undefined' && DATA.forcing && DATA.forcing.rain_p50)
        ? (DATA.forcing.rain_p50[hour] || 0) / 60.0 : 0;
      if (this.waterMesh) {
        this.waterMesh.position.y = waterH;
        this.waterMesh.visible = !!(this.show && this.show.flood !== false);
        if (this.waterMesh.material && this.waterMesh.material.uniforms) {
          this.waterMesh.material.uniforms.uTime.value = this.waterPhase;
          this.waterMesh.material.uniforms.uDepth.value = waterH;
          this.waterMesh.material.uniforms.uRain.value = Math.min(1.5, rain);
        } else if (this.waterMesh.material && this.waterMesh.material.normalMap) {
          this.waterMesh.material.normalMap.offset.x = this.waterPhase * 0.03;
          this.waterMesh.material.normalMap.offset.y = this.waterPhase * 0.05;
        }
      }
      if (this.waterBody) {
        this.waterBody.position.y = Math.max(0.02, waterH - 0.01);
        this.waterBody.visible = !!(this.show && this.show.flood !== false);
      }
      if (this.block) {
        this.block.telemetry = this.block.telemetry || {};
        this.block.telemetry.water_depth_m = waterH;
        this.block.telemetry.status = waterH < 0.05 ? 'Dry curb' : (waterH < 0.15 ? 'Gutter ponding' : (waterH < 0.5 ? 'Sidewalk & Subway Ingress' : 'Severe street inundation'));
        this.updateStreetTelemetry(this.block);
      }
      this.buildingMeshes.forEach((mesh) => {
        const peak = mesh.userData.peak || 0;
        let hmax = peak * ratio;
        if (giMode) hmax *= 0.72;
        const wet = mesh.userData.wetBand;
        const wl = mesh.userData.waterline;
        if (wet) {
          const bandH = Math.max(0.05, Math.min(mesh.userData.heightroof * 0.45, hmax));
          if (hmax >= 0.05) {
            wet.visible = true;
            wet.scale.y = Math.max(1, bandH / 0.05);
            wet.position.y = bandH / 2;
            // Darkened wet masonry — keep architectural materials above the band
            wet.material.color.setHex(hmax > 0.5 ? 0x2a1014 : (hmax > 0.15 ? 0x2a1a10 : 0x1a2430));
          } else {
            wet.visible = false;
          }
        }
        if (wl) {
          if (hmax >= 0.05) {
            wl.visible = true;
            wl.position.y = Math.min(mesh.userData.heightroof * 0.45, hmax) + 0.02;
          } else {
            wl.visible = false;
          }
        }
        mesh.visible = !(this.show && this.show.buildings === false);
      });
      if (this.streetGroup) this.streetGroup.visible = true;
    },

    updateOrbitCamera() {
      if (this.streetView) return;
      const x = this.target.x + Math.sin(this.yaw) * Math.cos(this.pitch) * this.camRadius;
      const y = this.target.y + Math.sin(this.pitch) * this.camRadius;
      const z = this.target.z + Math.cos(this.yaw) * Math.cos(this.pitch) * this.camRadius;
      this.camera.position.set(x, Math.max(8, y), z);
      this.camera.lookAt(this.target);
    },

    diveToStreetView(hitPoint) {
      this.streetView = true;
      this.ensureDepthRuler();
      this.setStreetCameraPreset('eye');
      const lbl = document.getElementById('view-mode-label');
      if (lbl) lbl.textContent = 'Camera: Eye-Level Curb';
      if (typeof setBadge === 'function') setBadge('STREET-LEVEL FLOOD VIEW · ORBIT + PBR WATER');
    },

    exitStreetView() {
      this.streetView = false;
      this.diveAnim = null;
      this.camRadius = 380;
      this.pitch = 0.35;
      this.updateOrbitCamera();
      const lbl = document.getElementById('view-mode-label');
      if (lbl) lbl.textContent = 'Camera: 3D City';
      if (typeof setBadge === 'function') setBadge('3D CITY · EXTRUDED ARCHITECTURE');
      if (typeof exitStreetViewToCity === 'function') exitStreetViewToCity();
    },

    bindInput(canvas) {
      let dragging = false, lx = 0, ly = 0, button = 0;
      canvas.addEventListener('mousedown', (e) => {
        dragging = true; lx = e.clientX; ly = e.clientY; button = e.button;
      });
      window.addEventListener('mouseup', () => { dragging = false; });
      window.addEventListener('mousemove', (e) => {
        if (!dragging) return;
        const dx = e.clientX - lx, dy = e.clientY - ly;
        lx = e.clientX; ly = e.clientY;
        if (this.streetView) {
          // Smooth damped OrbitControls: left-drag orbit, shift/right-drag tilt boost
          const sens = (button === 2 || e.shiftKey) ? 0.007 : 0.005;
          this.orbitVel.yaw -= dx * sens;
          this.orbitVel.pitch += dy * sens * 0.7;
        } else {
          this.yaw -= dx * 0.005;
          this.pitch = Math.max(0.08, Math.min(1.2, this.pitch + dy * 0.004));
          this.updateOrbitCamera();
        }
      });
      canvas.addEventListener('contextmenu', (e) => e.preventDefault());
      canvas.addEventListener('wheel', (e) => {
        e.preventDefault();
        if (this.streetView) {
          this.orbitVel.radius += (e.deltaY > 0 ? 1.8 : -1.8);
          return;
        }
        this.camRadius = Math.max(40, Math.min(1600, this.camRadius * (e.deltaY < 0 ? 0.9 : 1.12)));
        this.updateOrbitCamera();
      }, { passive: false });
      canvas.addEventListener('click', (e) => {
        const tip = document.getElementById('tip');
        if (!tip) return;
        const rect = canvas.getBoundingClientRect();
        const mouse = new THREE.Vector2(
          ((e.clientX - rect.left) / rect.width) * 2 - 1,
          -((e.clientY - rect.top) / rect.height) * 2 + 1
        );
        const ray = new THREE.Raycaster();
        ray.setFromCamera(mouse, this.camera);
        const hits = ray.intersectObjects(this.buildingMeshes, true);
        if (!hits.length) { tip.style.display = 'none'; return; }
        let obj = hits[0].object;
        while (obj && !obj.userData.kind) obj = obj.parent;
        if (!obj || obj.userData.kind !== 'building') { tip.style.display = 'none'; return; }
        const p = obj.userData.props || {};
        const peak = obj.userData.peak || 0;
        const hourScales = (typeof DATA !== 'undefined' && DATA.hour_scales) || [1];
        const peakScale = Math.max.apply(null, hourScales.concat([1e-6]));
        const scale = hourScales[typeof hour !== 'undefined' ? hour : 14] || 1;
        let hmax = peak * (scale / peakScale);
        tip.style.display = 'block';
        tip.style.left = (e.clientX + 12) + 'px';
        tip.style.top = (e.clientY + 12) + 'px';
        tip.innerHTML = `<strong>${p.id || 'Building'}</strong> · ${obj.userData.typology}`
          + `<br/>Flood depth ${hmax.toFixed(2)} m (${(hmax * 3.28084).toFixed(1)} ft)`
          + `<br/>Height ${obj.userData.heightroof.toFixed(1)} m`
          + `<br/>Damage $${Math.round(+(p.damage_usd || 0)).toLocaleString()}`;
      });
      window.addEventListener('keydown', (e) => {
        if (e.key === 'Escape' && this.streetView) this.exitStreetView();
        // Camera preset hotkeys 1/2/3 — no WASD pitch traps
        if (this.streetView && e.key === '1') this.setStreetCameraPreset('eye');
        if (this.streetView && e.key === '2') this.setStreetCameraPreset('overview');
        if (this.streetView && e.key === '3') this.setStreetCameraPreset('stoop');
      });
    },

    tickOrbitDamping(dt) {
      if (!this.streetView || !this.OrbitControls) return;
      const damp = Math.exp(-6 * dt);
      this.orbitYaw += this.orbitVel.yaw;
      this.orbitPitch = Math.max(0.02, Math.min(1.35, this.orbitPitch + this.orbitVel.pitch));
      this.orbitRadius = Math.max(6, Math.min(80, this.orbitRadius + this.orbitVel.radius));
      this.orbitVel.yaw *= damp;
      this.orbitVel.pitch *= damp;
      this.orbitVel.radius *= damp;
      this.applyOrbitCamera(false);
    },

    tickDive() {
      // Dive animation replaced by instant OrbitControls preset framing
      this.diveAnim = null;
    },

    resize(container) {
      if (!this.renderer || !this.camera) return;
      const w = (container && container.clientWidth) || 960;
      const h = (container && container.clientHeight) || 720;
      this.camera.aspect = w / Math.max(h, 1);
      this.camera.updateProjectionMatrix();
      this.renderer.setSize(w, h, false);
    },

    setShow(show) {
      this.show = show || this.show;
      if (this.waterMesh) this.waterMesh.visible = !!(this.show && this.show.flood !== false);
      this.buildingMeshes.forEach((m) => { m.visible = !(this.show && this.show.buildings === false); });
    },

    setHour(h) {
      const scales = (typeof DATA !== 'undefined' && DATA.hour_scales) || [1];
      this.updateFlood(h, scales, typeof giMode !== 'undefined' && giMode);
    },

    zoomBy(f) {
      if (this.streetView) return;
      this.camRadius = Math.max(40, Math.min(1600, this.camRadius / f));
      this.updateOrbitCamera();
    },

    resetNyc() {
      this.exitStreetView();
      this.camRadius = 520;
      this.yaw = -0.6;
      this.pitch = 0.42;
      this.target.set(0, 0, 0);
      this.updateOrbitCamera();
    },

    render() {
      if (!this.ready || !this.renderer) return;
      this.renderer.render(this.scene, this.camera);
    },

    animate() {
      if (!this.ready) return;
      const dt = this.clock ? this.clock.getDelta() : 0.016;
      this.waterPhase += dt;
      this.tickDive();
      this.tickOrbitDamping(dt);
      if (this.waterMesh && this.waterMesh.material && this.waterMesh.material.normalMap) {
        this.waterMesh.material.normalMap.offset.x = this.waterPhase * 0.04;
        this.waterMesh.material.normalMap.offset.y = this.waterPhase * 0.06;
      }
      // Live floating depth ruler 0.00m → 1.50m at the curb
      if (this.depthRulerMark && this.waterMesh) {
        const wy = this.waterMesh.position.y || 0.02;
        this.depthRulerMark.position.y = Math.max(0.05, Math.min(1.5, wy));
      }
      this.render();
      requestAnimationFrame(() => this.animate());
    },
  };

  // Export builders for tests / introspection
  NYCThreePBREngine.buildGlassCurtainWallMaps = buildGlassCurtainWallMaps;
  NYCThreePBREngine.buildPreWarBrickMaps = buildPreWarBrickMaps;
  NYCThreePBREngine.buildBrownstoneMaps = buildBrownstoneMaps;
  NYCThreePBREngine.TYPOLOGY = TYPOLOGY;
  NYCThreePBREngine.typologyForHeight = typologyForHeight;

  global.NYCThreePBREngine = NYCThreePBREngine;
})(typeof window !== 'undefined' ? window : globalThis);
