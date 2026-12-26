#version 330
in vec3 radiance;
out vec4 pixel;
void main() {
    vec2 v = gl_PointCoord * 2.0 - 1.0;
    float r = dot(v, v);
    pixel = vec4(radiance * (0.75 * exp(-6.0*r) + 0.055 * exp(-2.5*r)), 1.0);
}
