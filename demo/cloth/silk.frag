#version 330
in vec3 n;
in vec2 uv;
in vec3 world;
uniform int mode;
uniform vec3 center;
out vec4 color;

float line(float x,float w){
    float aa=max(fwidth(x)*.65,.0003);
    return 1.-smoothstep(w-aa,w+aa,abs(x));
}

float foil(vec2 p){
    float r=length(p);
    float a=atan(p.y,p.x);
    vec2 edge=vec2(2.2,1.43)-abs(p);
    float e=min(edge.x,edge.y);
    float m=max(line(e-.092,.014),line(e-.148,.004));
    m=max(m,line(r-.847,.008)+line(r-.888,.003));
    // An eclipsed sun with alternating long and short rays.
    float crescent=(1.-smoothstep(.506,.513,r))*smoothstep(.426,.435,length(p-vec2(.17,.105)));
    m=max(m,crescent);
    float spokes=line(sin(a*32.)*r,.067);
    m=max(m,spokes*smoothstep(.54,.58,r)*(1.-smoothstep(.66,.67,r)));
    float longRay=line(sin(a*8.)*r,.046);
    m=max(m,longRay*smoothstep(.58,.61,r)*(1.-smoothstep(.78,.79,r)));
    vec2 s=abs(p-vec2(.202,.086));
    m=max(m,1.-smoothstep(.19,.205,s.x+s.y+22.*s.x*s.y));
    vec2 diamond=abs(abs(p)-vec2(1.61,.0));
    m=max(m,line(diamond.x+diamond.y-.116,.009));
    m=max(m,line(p.y,.006)*smoothstep(.93,.98,abs(p.x))*(1.-smoothstep(1.46,1.49,abs(p.x))));
    m=max(m,line(edge.x+edge.y-.53,.008)*smoothstep(.085,.096,e));
    return clamp(m,0.,1.);
}

void main(){
    if(mode>=3){color=vec4(.018,.032,.053,1.);return;}
    vec3 v=normalize(vec3(-.30,.25,1.));
    vec3 normal=normalize(n);
    if(dot(normal,v)<0.)normal=-normal;
    vec3 l=normalize(vec3(-.65,.75,.65));
    vec3 h=normalize(v+l);
    float diffuse=max(0.,dot(normal,l));
    float spec=max(0.,dot(h,normal));
    float rim=pow(1.-max(0.,dot(normal,v)),3.);
    vec3 rgb;
    if(mode==1 || mode==2){
        vec3 base=mode==1 ? vec3(1.,.21,.047) : vec3(1.,.59,.18);
        rgb=base*(.24+.79*diffuse)+vec3(1.,.79,.46)*pow(spec,46.)+.46*rim;
        rgb+=vec3(.36,.13,.043)*max(0.,-normal.y);
    }else{
        vec2 p=(uv-.5)*vec2(4.4,-2.86);
        float weave=.96+.04*sin(p.x*226.)*sin(p.y*210.);
        vec3 silk=mix(vec3(.014,.092,.19),vec3(.016,.55,.62),uv.y*.74+.2);
        rgb=silk*(.26+diffuse*.89)*weave;
        rgb+=vec3(.14,.37,.39)*pow(spec,13.)+vec3(.1,.24,.36)*rim;
        rgb+=vec3(.07,.11,.245)*max(0.,normal.x);
        vec3 gold=vec3(1.,.65,.20)*(.46+.66*diffuse)+vec3(.5,.49,.36)*pow(spec,9.);
        rgb=mix(rgb,gold,foil(p));
        float d=length(world-center);
        rgb*=.64+.36*smoothstep(.60,1.,d);
    }
    color=vec4(rgb,1.);
}
