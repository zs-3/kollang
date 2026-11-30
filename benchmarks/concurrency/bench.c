#define _POSIX_C_SOURCE 200809L
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

typedef struct { int64_t n, seed, result; } work_args;
static int64_t work(int64_t n, int64_t seed) {
    int64_t s=seed;
    for(int64_t i=0;i<n;i++) s=(s*1103515245+12345)%2147483648LL;
    return s;
}
static void *work_thread(void *p) {
    work_args *a=(work_args*)p; a->result=work(a->n,a->seed); return NULL;
}
static void *noop_thread(void *p) {
    work_args *a=(work_args*)p; a->result=a->seed+1; return NULL;
}
static void *inc_thread(void *p) {
    work_args *a=(work_args*)p; a->result=a->seed+1; return NULL;
}
typedef struct {
    int64_t *items; size_t cap,head,tail,count; int closed;
    pthread_mutex_t mutex; pthread_cond_t readable,writable;
} queue_t;
static void queue_init(queue_t *q,size_t cap) {
    q->items=(int64_t*)calloc(cap,sizeof(int64_t)); q->cap=cap;
    q->head=q->tail=q->count=0; q->closed=0;
    pthread_mutex_init(&q->mutex,NULL); pthread_cond_init(&q->readable,NULL);
    pthread_cond_init(&q->writable,NULL);
}
static void queue_send(queue_t *q,int64_t v) {
    pthread_mutex_lock(&q->mutex);
    while(q->count==q->cap) pthread_cond_wait(&q->writable,&q->mutex);
    q->items[q->tail]=v; q->tail=(q->tail+1)%q->cap; q->count++;
    pthread_cond_signal(&q->readable); pthread_mutex_unlock(&q->mutex);
}
static int queue_receive(queue_t *q,int64_t *v) {
    pthread_mutex_lock(&q->mutex);
    while(q->count==0&&!q->closed) pthread_cond_wait(&q->readable,&q->mutex);
    if(q->count==0){pthread_mutex_unlock(&q->mutex);return 0;}
    *v=q->items[q->head];q->head=(q->head+1)%q->cap;q->count--;
    pthread_cond_signal(&q->writable);pthread_mutex_unlock(&q->mutex);return 1;
}
static void queue_close(queue_t *q) {
    pthread_mutex_lock(&q->mutex);q->closed=1;
    pthread_cond_broadcast(&q->readable);pthread_mutex_unlock(&q->mutex);
}
static void *producer_thread(void *p) {
    work_args *a=(work_args*)p;queue_t *q=(queue_t*)(intptr_t)a->seed;
    for(int64_t i=0;i<a->n;i++)queue_send(q,i);queue_close(q);return NULL;
}
static void *consumer_thread(void *p) {
    work_args *a=(work_args*)p;queue_t *q=(queue_t*)(intptr_t)a->seed;int64_t v;
    while(queue_receive(q,&v))a->result+=v;return NULL;
}
int main(int argc,char **argv) {
    if(argc<2)return 2;const char *mode=argv[1];
    if(!strcmp(mode,"spawn")) {
        int64_t n=argc>2?atoll(argv[2]):50000,sum=0;
        for(int64_t i=0;i<n;i++){pthread_t t;work_args a={0,i,0};
            if(pthread_create(&t,NULL,noop_thread,&a))return 3;
            pthread_join(t,NULL);sum+=a.result;}
        printf("%lld\n",(long long)sum);
    } else if(!strcmp(mode,"split")) {
        int k=argc>2?atoi(argv[2]):1;int64_t total=argc>3?atoll(argv[3]):800000000;
        pthread_t *ts=calloc((size_t)k,sizeof(*ts));work_args *as=calloc((size_t)k,sizeof(*as));int64_t sum=0;
        for(int i=0;i<k;i++){as[i]=(work_args){total/k,i+1,0};if(pthread_create(&ts[i],NULL,work_thread,&as[i]))return 3;}
        for(int i=0;i<k;i++){pthread_join(ts[i],NULL);sum+=as[i].result;}
        printf("%lld\n",(long long)sum);free(ts);free(as);
    } else if(!strcmp(mode,"chan")) {
        int64_t n=argc>2?atoll(argv[2]):200000;queue_t q;queue_init(&q,1);
        pthread_t prod,cons;work_args p={n,(int64_t)(intptr_t)&q,0},c={0,(int64_t)(intptr_t)&q,0};
        if(pthread_create(&prod,NULL,producer_thread,&p)||pthread_create(&cons,NULL,consumer_thread,&c))return 3;
        pthread_join(prod,NULL);pthread_join(cons,NULL);printf("%lld\n",(long long)c.result);
        free(q.items);pthread_mutex_destroy(&q.mutex);pthread_cond_destroy(&q.readable);pthread_cond_destroy(&q.writable);
    } else if(!strcmp(mode,"fanout")) {
        int64_t n=argc>2?atoll(argv[2]):50000;pthread_t *ts=calloc((size_t)n,sizeof(*ts));
        work_args *as=calloc((size_t)n,sizeof(*as));int64_t sum=0;
        for(int64_t i=0;i<n;i++){as[i]=(work_args){0,i,0};if(pthread_create(&ts[i],NULL,inc_thread,&as[i]))return 3;}
        for(int64_t i=0;i<n;i++){pthread_join(ts[i],NULL);sum+=as[i].result;}
        printf("%lld\n",(long long)sum);free(ts);free(as);
    } else {fprintf(stderr,"unknown mode: %s\n",mode);return 2;}
    return 0;
}
