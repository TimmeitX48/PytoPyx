#version 330
out vec4 color;
void main(){
    vec2 q = (gl_FragCoord.xy - vec2(640,360))/151.2;
    float halo = exp(-dot(q-vec2(-0.9,1.1),q-vec2(-0.9,1.1))*0.14);
    vec3 wall = vec3(.021,.034,.062) + halo*vec3(.088,.143,.175);
    float z = -(q.y+1.65)*4.0;
    if(z > -2.5){
        vec2 uv = vec2(q.x-0.30*z,z)/.6;
        vec2 g = abs(fract(uv-.5)-.5)/fwidth(uv);
        float grid = 1.0 - min(min(g.x,g.y),1.0);
        vec3 floorColor = vec3(.052,.086,.134) + .049*grid;
        floorColor += vec3(.05,.068,.08)*exp(-.23*dot(q,q));
        wall = mix(wall,floorColor,smoothstep(-2.5,-.6,z));
    }
    color = vec4(wall,1);
}
