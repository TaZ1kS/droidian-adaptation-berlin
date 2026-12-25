typedef unsigned long size_t;
typedef unsigned char uint8_t;

extern void *dlsym(void *handle, const char *symbol);
extern int __android_log_print(int prio, const char *tag, const char *fmt, ...);
extern void _exit(int status);
extern void *memset(void *s, int c, size_t n);

struct std_vec {
    void *begin;
    void *end;
    void *cap;
};

/*
 * Intercept IKeymasterDevice::registerAsService(this, name) so we can
 * initialize the Keymaster 4.1 TA shared HMAC key using its own parameters
 * (required by gatekeeper@1.0-service-qti on SM7325 / berlin before
 * enroll()/verify() will issue a HardwareAuthToken instead of status -30).
 */
int _ZN7android8hardware9keymaster4V4_116IKeymasterDevice17registerAsServiceERKNSt3__112basic_stringIcNS4_11char_traitsIcEENS4_9allocatorIcEEEE(void *self, const void *name) {
    (void)name;
    /* Keymaster41Device embeds Keymaster4Device at +8, which stores KeymasterHalDevice* at +8 */
    void *hal = *(void **)((uint8_t *)self + 16);

    int (*get_hmac)(void *, void *) =
        dlsym((void *)0, "_ZN15keymasterdevice18KeymasterHalDevice27get_hmac_sharing_parametersEP21hmac_sharing_params_t");
    int (*comp_hmac)(void *, struct std_vec *, struct std_vec *) =
        dlsym((void *)0, "_ZN15keymasterdevice18KeymasterHalDevice19compute_shared_hmacENSt3__16vectorI21hmac_sharing_params_tNS1_9allocatorIS3_EEEERNS2_IhNS4_IhEEEE");

    if (!hal || !get_hmac || !comp_hmac) {
        __android_log_print(6, "BERLIN_KM_INIT", "missing symbols hal=%p get=%p comp=%p", hal, get_hmac, comp_hmac);
        _exit(1);
    }

    /* QTI hmac_sharing_params_t is 64 bytes (verified on berlin TA 4.1 / 4.558) */
    uint8_t hp[64];
    memset(hp, 0, sizeof(hp));
    int rc = get_hmac(hal, hp);
    if (rc != 0) {
        __android_log_print(6, "BERLIN_KM_INIT", "get_hmac_sharing_parameters failed rc=%d", rc);
        _exit(2);
    }

    struct std_vec in_v = { hp, hp + sizeof(hp), hp + sizeof(hp) };
    struct std_vec out_v = { 0, 0, 0 };
    int rc2 = comp_hmac(hal, &in_v, &out_v);
    size_t out_len = (size_t)((uint8_t *)out_v.end - (uint8_t *)out_v.begin);
    __android_log_print(4, "BERLIN_KM_INIT", "compute_shared_hmac rc=%d out_len=%lu", rc2, (unsigned long)out_len);
    _exit(rc2 == 0 ? 0 : 3);
    return 0;
}
