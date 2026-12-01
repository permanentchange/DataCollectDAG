// Embedded in index.html: local script resources work without fetch or a server.
const frameCache = new Map(), pendingFrames = new Map();
let projectionRange = [...data.projection.pcd_range];
const unpack = (text, Type) => {
    const bytes = Uint8Array.from(atob(text), c => c.charCodeAt(0));
    return new Type(bytes.buffer);
};
function paintProjections() {
    const r = projectionRange;
    byId('bev-settings').textContent = 'BEV X ['+data.bounds.slice(0,2)+'] / Y ['+data.bounds.slice(2)+'] / Z ['+data.z_range+'] m · 投影 X ['+r.slice(0,2)+'] / Y ['+r.slice(2,4)+'] / Z ['+r.slice(4)+'] m';
    requestAnimationFrame(() => document.querySelectorAll('canvas.projection').forEach(c => c.paint()));
}
window.receiveProjection = async (token, encoded) => {
    try {
        if (token !== data.frames[selection[position]].token) {
            pendingFrames.get(token)?.remove(); pendingFrames.delete(token); return;
        }
        if (typeof DecompressionStream !== 'function') throw Error('请使用支持数据解压的现代 Chrome / Edge 浏览器');
        const stream = new Blob([unpack(encoded, Uint8Array)]).stream().pipeThrough(new DecompressionStream('gzip'));
        const raw = await new Response(stream).json();
        if (token !== data.frames[selection[position]].token) {
            pendingFrames.get(token)?.remove(); pendingFrames.delete(token); return;
        }
        const loaded = {xyz:unpack(raw.xyz, Float32Array), colors:unpack(raw.colors, Uint8Array), cameras:{}};
        for (const [key, camera] of Object.entries(raw.cameras)) loaded.cameras[key] = {
            indices:unpack(camera.indices, Uint32Array), pixels:unpack(camera.pixels, Uint32Array)};
        frameCache.delete(token); frameCache.set(token, loaded);
        while (frameCache.size > 2) {
            const current = data.frames[selection[position]].token;
            frameCache.delete([...frameCache.keys()].find(key => key !== current));
        }
        pendingFrames.get(token)?.remove(); pendingFrames.delete(token);
        paintProjections();
    } catch (error) {
        pendingFrames.get(token)?.remove(); pendingFrames.delete(token);
        document.querySelectorAll('canvas.projection').forEach(c => {
            if (c.frameToken === token) c.parentElement.querySelector('.projection-status').textContent = String(error);
        });
    }
};
function loadProjection(frame) {
    if (frameCache.has(frame.token) || pendingFrames.has(frame.token)) return;
    const script = document.createElement('script');
    script.src = frame.projection_data;
    script.onerror = () => {
        script.remove(); pendingFrames.delete(frame.token);
        document.querySelectorAll('canvas.projection').forEach(c => {
            if (c.frameToken === frame.token) c.parentElement.querySelector('.projection-status').textContent = '投影数据加载失败';
        });
    };
    pendingFrames.set(frame.token, script); document.head.append(script);
}
function attachProjection(view, original, spec, state) {
    const canvas = node('canvas', 'projection'); canvas.frameToken = spec.frame.token;
    const status = node('div', 'projection-status');
    view.append(canvas, status);
    canvas.paint = () => {
        const w = view.clientWidth, h = view.clientHeight, dpr = devicePixelRatio || 1;
        if (!w || !h) return;
        if (canvas.width !== Math.round(w*dpr) || canvas.height !== Math.round(h*dpr)) {
            canvas.width = Math.round(w*dpr); canvas.height = Math.round(h*dpr);
        }
        const ctx = canvas.getContext('2d'); ctx.setTransform(dpr,0,0,dpr,0,0); ctx.clearRect(0,0,w,h);
        if (!original.complete || !original.naturalWidth) {status.textContent = '原图未加载，暂不显示投影'; return;}
        if (!byId('show-overlay').checked) {status.textContent = '仅原图'; return;}
        if (typeof DecompressionStream !== 'function') {status.textContent = '请使用支持数据解压的现代 Chrome / Edge 浏览器'; return;}
        const loaded = frameCache.get(spec.frame.token);
        if (!loaded) {status.textContent = '正在加载投影点…'; return;}
        const camera = loaded.cameras[spec.camera.sensor_token];
        if (!camera) {status.textContent = '投影不可用'; return;}
        const {scale,x,y} = state();
        const fit = Math.min(w/original.naturalWidth, h/original.naturalHeight);
        const left = (w-original.naturalWidth*fit)/2, top = (h-original.naturalHeight*fit)/2;
        const size = Number(byId('point-size').value), r = size/2;
        ctx.globalAlpha = Number(byId('opacity').value);
        let count = 0;
        const xyz=loaded.xyz, rgb=loaded.colors, range=projectionRange;
        for (let j=0;j<camera.indices.length;j++) {
            const i=camera.indices[j]*3;
            if (xyz[i]<range[0] || xyz[i]>range[1] || xyz[i+1]<range[2] || xyz[i+1]>range[3] || xyz[i+2]<range[4] || xyz[i+2]>range[5]) continue;
            count++;
            const px=(left+camera.pixels[j*2]*fit-w/2)*scale+w/2+x;
            const py=(top+camera.pixels[j*2+1]*fit-h/2)*scale+h/2+y;
            if (px+r<0 || px-r>w || py+r<0 || py-r>h) continue;
            ctx.fillStyle=`rgb(${rgb[i]},${rgb[i+1]},${rgb[i+2]})`;
            ctx.fillRect(px-r,py-r,size,size);
        }
        canvas.dataset.pointCount=String(count);
        status.textContent=`当前范围 ${count.toLocaleString()} 点 · 点径 ${size} px`;
    };
    original.addEventListener('load', paintProjections);
    original.addEventListener('error', paintProjections);
    loadProjection(spec.frame); paintProjections();
}
const rangeFields = [];
for (let axis=0;axis<3;axis++) {
    const group=node('label','', 'XYZ'[axis]+' (m) ');
    for (let side=0;side<2;side++) {
        const field=node('input'); field.type='number'; field.step='any'; field.id=`range-${axis*2+side}`;
        field.setAttribute('aria-label','XYZ'[axis]+(side?' 最大值':' 最小值'));
        field.value=projectionRange[axis*2+side]; group.append(field); rangeFields.push(field);
        field.addEventListener('input',()=>{
            const values=rangeFields.map(f=>f.value.trim()===''?NaN:Number(f.value));
            const valid=values.every(Number.isFinite) && [0,2,4].every(i=>values[i]<values[i+1]);
            byId('range-error').textContent=valid?'':'请填写有限数值，且每轴最小值小于最大值';
            if(valid){projectionRange=values; paintProjections();}
        });
    }
    byId('range-fields').append(group);
}
byId('point-size').value=data.projection.point_size;
byId('point-size').addEventListener('input', paintProjections);
byId('reset-projection').addEventListener('click',()=>{
    projectionRange=[...data.projection.pcd_range]; rangeFields.forEach((f,i)=>f.value=projectionRange[i]);
    byId('point-size').value=data.projection.point_size; byId('opacity').value=.5;
    byId('range-error').textContent=''; paintProjections();
});
new ResizeObserver(paintProjections).observe(document.body);
window.addEventListener('resize', paintProjections);
