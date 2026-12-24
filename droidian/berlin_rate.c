#define _GNU_SOURCE
#include <dlfcn.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <inttypes.h>
#include <limits.h>

typedef void *(*original_fn)(void *);
typedef void *(*android_open_fn)(const char *,int);
typedef void *(*android_sym_fn)(void *,const char *);
typedef int (*get_fn)(void *,uint64_t,uint32_t *);
typedef int (*set_fn)(void *,uint64_t,uint32_t);
struct cfg { uint32_t id; int32_t width,height; int64_t period; };
static struct cfg modes[64]; static size_t n; static void *seen[64]; static size_t ns;
static int collect(void *node, unsigned depth) {
 if (!node) return 1;
 if (depth>64 || ns>=64) return 0;
 for(size_t i=0;i<ns;i++) if(seen[i]==node) return 0;
 seen[ns++]=node;
 char *p=node; void *left,*right,*cfg; uint32_t id;
 memcpy(&left,p,8); memcpy(&right,p+8,8); memcpy(&id,p+0x20,4); memcpy(&cfg,p+0x28,8);
 if(!cfg || !collect(left,depth+1) || n>=64) return 0;
 struct cfg *c=&modes[n++]; c->id=id;
 memcpy(&c->width,(char*)cfg+0xc,4); memcpy(&c->height,(char*)cfg+0x10,4); memcpy(&c->period,(char*)cfg+0x18,8);
 if(c->width<100 || c->width>10000 || c->height<100 || c->height>10000 || c->period<3000000 || c->period>100000000) return 0;
 return collect(right,depth+1);
}
static long desired(void) {
 const char *s=getenv("BERLIN_REFRESH_HZ"); char buf[128];
 if(!s||!*s) { FILE *f=fopen("/etc/default/berlin-rate","r"); if(!f)return 0; s=NULL; while(fgets(buf,sizeof buf,f)) if(!strncmp(buf,"BERLIN_REFRESH_HZ=",18)){s=buf+18; break;} fclose(f); if(!s)return 0; }
 char *end; long hz=strtol(s,&end,10); if(end==s) return 0; while(*end==' '||*end=='\n'||*end=='\r'||*end=='\t')end++; return *end||hz<1||hz>1000?0:hz;
}
void *hwc2_compat_display_get_active_config(void *display) {
 static original_fn original; static int done;
 if(!original) original=(original_fn)dlsym(RTLD_NEXT,"hwc2_compat_display_get_active_config");
 if(!original) {fprintf(stderr,"[berlin-rate] missing original function\n"); return NULL;}
 if(done || !display) return original(display);
 done=1;
 void *self=NULL,*composer=NULL,*root=NULL; uint64_t disp=0; size_t count=0;
 memcpy(&self,display,8); if(!self)return original(display);
 memcpy(&composer,self,8); memcpy(&disp,(char*)self+0x10,8); memcpy(&root,(char*)self+0x50,8); memcpy(&count,(char*)self+0x58,8);
 if(!composer || !root || count==0 || count>64 || !collect(root,0) || n!=count){fprintf(stderr,"[berlin-rate] invalid config tree count=%zu visited=%zu\n",count,n);return original(display);}
 for(size_t i=0;i<n;i++) fprintf(stderr,"[berlin-rate] cfg=%u %dx%d vsync=%" PRId64 " (%.2f Hz)\n",modes[i].id,modes[i].width,modes[i].height,modes[i].period,1e9/(double)modes[i].period);
 android_open_fn ao=(android_open_fn)dlsym(RTLD_DEFAULT,"android_dlopen"); android_sym_fn as=(android_sym_fn)dlsym(RTLD_DEFAULT,"android_dlsym");
 if(!ao||!as) {fprintf(stderr,"[berlin-rate] android linker unavailable\n");return original(display);}
 void *h=ao("libhwc2_compat_layer.so",RTLD_LAZY); if(!h)return original(display);
 get_fn get=(get_fn)as(h,"_ZN7android4Hwc28Composer15getActiveConfigEmPj"); set_fn set=(set_fn)as(h,"_ZN7android4Hwc28Composer15setActiveConfigEmj");
 if(!get||!set)return original(display);
 uint32_t cur; if(get(composer,disp,&cur))return original(display);
 struct cfg *current=NULL,*best=NULL; for(size_t i=0;i<n;i++)if(modes[i].id==cur)current=&modes[i];
 long hz=desired(); if(!current || !hz){fprintf(stderr,"[berlin-rate] active=%u requested=%ld (unchanged)\n",cur,hz);return original(display);}
 double delta=2.000001; for(size_t i=0;i<n;i++){struct cfg *c=&modes[i]; if(c->width!=current->width||c->height!=current->height)continue; double d=1e9/(double)c->period-hz; if(d<0)d=-d; if(d<delta){delta=d;best=c;}}
 if(!best){fprintf(stderr,"[berlin-rate] no matching config for %ld Hz\n",hz);return original(display);}
 int switched=0; if(best->id!=cur){int rc=set(composer,disp,best->id); fprintf(stderr,"[berlin-rate] setActiveConfig(%u) -> rc=%d\n",best->id,rc); switched=(rc==0);}else fprintf(stderr,"[berlin-rate] config %u already active\n",cur);
 void *result=original(display); if(!result&&switched){int rc=set(composer,disp,cur);fprintf(stderr,"[berlin-rate] rollback config %u rc=%d\n",cur,rc);result=original(display);}
 if(result&&switched&&best->id!=cur){
  char *r=result;
  for(size_t off=0;off+16<=36;off+=4){
   int32_t w=0,h=0; memcpy(&w,r+off,4); memcpy(&h,r+off+4,4);
   if(w==current->width&&h==current->height){
    size_t poff=(off+8+7)&~(size_t)7;
    if(poff+8<=40){
     int64_t p=0; memcpy(&p,r+poff,8);
     if(p==current->period){
      memcpy(r+poff,&best->period,8);
      fprintf(stderr,"[berlin-rate] updated returned vsync %" PRId64 " -> %" PRId64 "\n",p,best->period);
      break;
     }
    }
   }
  }
 }
 return result;
}
