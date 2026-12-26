#version 330
uniform sampler2D light;
uniform vec2 size;
out vec4 pixel;

float hash(vec2 p) {
    vec3 q = fract(p.xyx * vec3(0.1031, 0.1030, 0.0973));
    q += dot(q, q.yzx + 33.33);
    return fract((q.x + q.y) * q.z);
}

void main() {
    vec2 uv = gl_FragCoord.xy / size;
    vec2 p = (uv - 0.5) * size / size.y;
    vec3 core = textureLod(light, uv, 0.0).rgb;
    vec3 halo = vec3(0);
    // Reconstruct a broad glow from progressively smaller HDR textures.
    for (int i=1; i<=7; ++i) {
        float level = float(i);
        vec2 delta = 0.45 * exp2(level) / size;
        halo += 0.25 * (textureLod(light, uv + delta, level).rgb
                      + textureLod(light, uv - delta, level).rgb
                      + textureLod(light, uv + delta * vec2(-1,1), level).rgb
                      + textureLod(light, uv + delta * vec2(1,-1), level).rgb);
    }
    vec3 rgb = 1.35 * core + 0.35 * halo;
    float energy = max(rgb.x, max(rgb.y, rgb.z));
    rgb += 0.026 * energy * energy;
    rgb = 1.0 - exp(-rgb);
    vec2 cell = p * 65.0;
    float seed = hash(floor(cell));
    vec2 d = fract(cell) - vec2(hash(floor(cell) + 13.0), hash(floor(cell) - 21.0));
    float stars = smoothstep(0.83, 1.0, seed) * exp(-dot(d,d)*220.0);
    vec3 sky = vec3(0.012, 0.021, 0.052) + vec3(0.045, 0.065, 0.105) * exp(-4.0 * dot(p,p));
    rgb = pow(rgb, vec3(0.60)) + sky + stars * vec3(0.42, 0.56, 0.72);
    rgb += (hash(gl_FragCoord.xy) - 0.5) / 160.0;
    pixel = vec4(rgb, 1.0);
}
