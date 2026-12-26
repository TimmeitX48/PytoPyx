#version 330
in vec2 position;
in vec3 style;
uniform vec2 size;
uniform float clock;
out vec3 radiance;

void main() {
    gl_Position = vec4(position * (2.0 * size.y / size), 0.0, 1.0);
    float flicker = 0.78 + 0.22 * sin(3.5 * clock + gl_VertexID * 0.47);
    gl_PointSize = max(1.0, style.y * size.y / 720.0);
    vec3 ice = mix(vec3(0.045, 0.21, 1.0), vec3(0.07, 1.0, 0.92), style.z);
    vec3 fire = mix(vec3(1.0, 0.046, 0.018), vec3(1.0, 0.56, 0.09), style.z);
    radiance = mix(ice, fire, style.x) * flicker;
}
