#version 330
in vec3 point;
in vec3 normal;
in vec2 tex;
uniform int mode;
uniform vec3 center;
uniform float radius;
out vec2 uv;
out vec3 n;
out vec3 world;
void main(){
    vec3 p = point;
    if(mode==1 || mode==2 || mode==4) p = center + point*radius;
    if(mode==3 || mode==4){
        float h = p.y + 1.65;
        p += vec3(.34,-1.,-.28)*h;
    }
    vec2 xy = p.xy + vec2(.30,-.25)*p.z;
    gl_Position = vec4(xy*vec2(.23625,.42), dot(p,vec3(.30,-.25,-1.))*.1,1.);
    n=normal;
    uv=tex;
    world=p;
}
