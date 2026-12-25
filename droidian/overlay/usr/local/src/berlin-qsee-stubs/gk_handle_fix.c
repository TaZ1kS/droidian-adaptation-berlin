typedef unsigned int uint32_t;
typedef unsigned long uint64_t;
typedef unsigned char uint8_t;

extern void *dlopen(const char *filename, int flags);
extern void *dlsym(void *handle, const char *symbol);
extern int __android_log_print(int prio, const char *tag, const char *fmt, ...);

/*
 * Isolate Droidian's Gatekeeper RPMB record from Android's uid=0 slot.
 * Slot A (Android) and Slot B (Droidian) share the hardware RPMB; if
 * droidian-fpd calls enroll(uid=0), QSEE Gatekeeper TA overwrites Android's
 * lockscreen credential slot and breaks Android PIN verification with
 * KeymasterUtils status -38.
 */
#define DROIDIAN_GK_UID 32011U

static uint32_t map_uid(uint32_t uid) {
    return (uid < 1000U) ? DROIDIAN_GK_UID : uid;
}

static uint32_t g_saved_uid = 0;
static uint32_t g_saved_len = 0;
static uint8_t g_saved_handle[256];

static void *get_real(const char *sym) {
    static void *h = 0;
    if (!h) {
        h = dlopen("/vendor/lib64/hw/android.hardware.gatekeeper@1.0-impl-qti.so", 2);
    }
    return h ? dlsym(h, sym) : 0;
}

/*
 * Work around Halium libbiometry_fp_api.so enroll callback calling
 * setToExternal() (mOwnsBuffer=0) on the HIDL reply parcel buffer returned
 * by IGatekeeper::enroll(). By the time IGatekeeper::verify() is invoked,
 * that buffer may be overwritten/freed, causing Keymaster/Gatekeeper TA to
 * return -30 (KM_ERROR_VERIFICATION_FAILED) and droidian-fpd to SIGSEGV.
 */
int _ZN19GatekeeperHalDevice6enrollEjPKhjS1_jS1_jPPhPj(
    void *self, uint32_t uid,
    const uint8_t *cur_handle, uint32_t cur_handle_len,
    const uint8_t *cur_pwd, uint32_t cur_pwd_len,
    const uint8_t *des_pwd, uint32_t des_pwd_len,
    uint8_t **out_handle, uint32_t *out_len)
{
    int (*real_fn)(void *, uint32_t, const uint8_t *, uint32_t, const uint8_t *, uint32_t,
                   const uint8_t *, uint32_t, uint8_t **, uint32_t *) =
        get_real("_ZN19GatekeeperHalDevice6enrollEjPKhjS1_jS1_jPPhPj");
    if (!real_fn) {
        return -1;
    }

    uint32_t muid = map_uid(uid);
    if (muid != uid) {
        __android_log_print(4, "BERLIN_GK_FIX", "enroll uid remap %u -> %u", uid, muid);
    }

    int rc = real_fn(self, muid, cur_handle, cur_handle_len, cur_pwd, cur_pwd_len,
                     des_pwd, des_pwd_len, out_handle, out_len);
    if (rc == 0 && out_handle && *out_handle && out_len && *out_len > 0 && *out_len <= sizeof(g_saved_handle)) {
        g_saved_uid = muid;
        g_saved_len = *out_len;
        for (uint32_t i = 0; i < g_saved_len; i++) {
            g_saved_handle[i] = (*out_handle)[i];
        }
    }
    return rc;
}

int _ZN19GatekeeperHalDevice6verifyEjmPKhjS1_jPPhPjPb(
    void *self, uint32_t uid, uint64_t challenge,
    const uint8_t *handle, uint32_t handle_len,
    const uint8_t *pwd, uint32_t pwd_len,
    uint8_t **out_hat, uint32_t *out_len, int *req_reenroll)
{
    int (*real_fn)(void *, uint32_t, uint64_t, const uint8_t *, uint32_t,
                   const uint8_t *, uint32_t, uint8_t **, uint32_t *, int *) =
        get_real("_ZN19GatekeeperHalDevice6verifyEjmPKhjS1_jPPhPjPb");
    if (!real_fn) {
        return -1;
    }

    uint32_t muid = map_uid(uid);
    if (muid != uid) {
        __android_log_print(4, "BERLIN_GK_FIX", "verify uid remap %u -> %u", uid, muid);
    }

    int rc = real_fn(self, muid, challenge, handle, handle_len, pwd, pwd_len,
                     out_hat, out_len, req_reenroll);
    if (rc == -30 && g_saved_len > 0 && muid == g_saved_uid && handle_len == g_saved_len) {
        int rc2 = real_fn(self, muid, challenge, g_saved_handle, g_saved_len, pwd, pwd_len,
                          out_hat, out_len, req_reenroll);
        __android_log_print(4, "BERLIN_GK_FIX",
                            "retried verify(uid=%u, len=%u) with cached handle: rc=%d hat_len=%u",
                            muid, g_saved_len, rc2, out_len ? *out_len : 0U);
        return rc2;
    }
    return rc;
}

int _ZN19GatekeeperHalDevice11delete_userEj(void *self, uint32_t uid) {
    int (*real_fn)(void *, uint32_t) =
        get_real("_ZN19GatekeeperHalDevice11delete_userEj");
    if (!real_fn) {
        return -1;
    }
    uint32_t muid = map_uid(uid);
    if (muid != uid) {
        __android_log_print(4, "BERLIN_GK_FIX", "delete_user uid remap %u -> %u", uid, muid);
    }
    return real_fn(self, muid);
}

int _ZN19GatekeeperHalDevice16delete_all_usersEv(void *self) {
    int (*real_del)(void *, uint32_t) =
        get_real("_ZN19GatekeeperHalDevice11delete_userEj");
    if (!real_del) {
        return -1;
    }
    __android_log_print(4, "BERLIN_GK_FIX",
                        "delete_all_users redirected to delete_user(%u) to protect Android RPMB",
                        DROIDIAN_GK_UID);
    return real_del(self, DROIDIAN_GK_UID);
}

int _ZN19GatekeeperHalDevice13enroll_legacyEjPKhjS1_jS1_jPPhPj(
    void *self, uint32_t uid,
    const uint8_t *cur_handle, uint32_t cur_handle_len,
    const uint8_t *cur_pwd, uint32_t cur_pwd_len,
    const uint8_t *des_pwd, uint32_t des_pwd_len,
    uint8_t **out_handle, uint32_t *out_len)
{
    int (*real_fn)(void *, uint32_t, const uint8_t *, uint32_t, const uint8_t *, uint32_t,
                   const uint8_t *, uint32_t, uint8_t **, uint32_t *) =
        get_real("_ZN19GatekeeperHalDevice13enroll_legacyEjPKhjS1_jS1_jPPhPj");
    if (!real_fn) {
        return -1;
    }
    uint32_t muid = map_uid(uid);
    if (muid != uid) {
        __android_log_print(4, "BERLIN_GK_FIX", "enroll_legacy uid remap %u -> %u", uid, muid);
    }
    return real_fn(self, muid, cur_handle, cur_handle_len, cur_pwd, cur_pwd_len,
                   des_pwd, des_pwd_len, out_handle, out_len);
}

int _ZN19GatekeeperHalDevice13verify_legacyEjmPKhjS1_jPPhPjPb(
    void *self, uint32_t uid, uint64_t challenge,
    const uint8_t *handle, uint32_t handle_len,
    const uint8_t *pwd, uint32_t pwd_len,
    uint8_t **out_hat, uint32_t *out_len, int *req_reenroll)
{
    int (*real_fn)(void *, uint32_t, uint64_t, const uint8_t *, uint32_t,
                   const uint8_t *, uint32_t, uint8_t **, uint32_t *, int *) =
        get_real("_ZN19GatekeeperHalDevice13verify_legacyEjmPKhjS1_jPPhPjPb");
    if (!real_fn) {
        return -1;
    }
    uint32_t muid = map_uid(uid);
    if (muid != uid) {
        __android_log_print(4, "BERLIN_GK_FIX", "verify_legacy uid remap %u -> %u", uid, muid);
    }
    return real_fn(self, muid, challenge, handle, handle_len, pwd, pwd_len,
                   out_hat, out_len, req_reenroll);
}

int _ZN19GatekeeperHalDevice18delete_user_legacyEj(void *self, uint32_t uid) {
    int (*real_fn)(void *, uint32_t) =
        get_real("_ZN19GatekeeperHalDevice18delete_user_legacyEj");
    if (!real_fn) {
        return -1;
    }
    uint32_t muid = map_uid(uid);
    if (muid != uid) {
        __android_log_print(4, "BERLIN_GK_FIX", "delete_user_legacy uid remap %u -> %u", uid, muid);
    }
    return real_fn(self, muid);
}

int _ZN19GatekeeperHalDevice23delete_all_users_legacyEv(void *self) {
    int (*real_del)(void *, uint32_t) =
        get_real("_ZN19GatekeeperHalDevice18delete_user_legacyEj");
    if (!real_del) {
        return -1;
    }
    __android_log_print(4, "BERLIN_GK_FIX",
                        "delete_all_users_legacy redirected to delete_user_legacy(%u) to protect Android RPMB",
                        DROIDIAN_GK_UID);
    return real_del(self, DROIDIAN_GK_UID);
}
