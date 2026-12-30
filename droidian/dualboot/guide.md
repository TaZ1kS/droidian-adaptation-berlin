# Motorola Edge 20 (`berlin`, SM7325) — RW Dual-Boot та Cold-Boot фікси

> Цей документ об'єднує актуальну архітектуру постійного **RW dual-boot** (`/data/linux/root_image.img` + `berlin-dualboot-rw.img`) та всі cold-boot фікси в одному місці.

## Пов'язана документація (вже існує)
- Базовий огляд порту: `DROIDIAN_PORT_SUMMARY.md`
- Опис підсистем:
  - `dualboot/README.md`
  - `lte/README.md`
  - `voice/README.md`
  - `camera/README.md`
  - `gps/README.md`
  - `bt/README.md`
- Безпека розділів: `PARTITION-SAFETY.md`
- Публічний GitHub-репозиторій: `droidian-adaptation-berlin` (`TaZ1kS/droidian-adaptation-berlin`)
- Фікси під конкретні додатки: `per-ap-guide.md`

---

## 1. Архітектура RW Dual-Boot

### Образ завантаження: `berlin-dualboot-rw.img`
Збирається скриптом `patch-boot-rw-rootfs.py` на базі `berlin-dualboot-ipa-return.img` (еталон залишається недоторканим).

Основні зміни в `initramfs` (`test-droidian-init.sh` та `wifi-v26/setup.sh`):
1. **Монтування `userdata` (`sde27`, `f2fs`) у `rw`:** `rw,nodev,nosuid,noexec`.
2. **Пряме монтування образу без RAM `overlayfs`:** шукає `/droidian/userdata/linux/root_image.img` (fallback `rootfs.img`), підключає `/dev/loop0` і монтує `ext4` з `rw,noatime` напряму в `/droidian/root`.
3. **Встановлення `berlin-audio-early` після монтування `$root`:** юніт і udev-правила копіюються безпосередньо в корінь Linux.
4. **Ідемпотентність між перезавантаженнями:**
   - `/var/lib/lxc/android/config` зберігається в `config.berlin-orig` і щоразу відновлюється перед повторним додаванням рядків.
   - `wifi-v26/setup.sh`: `ln -s` замінено на `ln -sf` для `berlin-wifi.service` (щоб не падало з `File exists`).
   - `berlin-v29-overlay`: `cp -a` замінено на `cp -af` (щоб не падало на існуючих symlink-ах).
5. **Pre-systemd VINTF:** XML-маніфести з `/usr/share/berlin-fix/vintf/*.xml` копіюються у `$vintf/manifest/` **до** запуску `systemd` (забезпечує холодний старт камери).
6. **Виправлення `berlin-wait-hwc`:** замість порівняння `/proc/<pid>/exe -ef ...` (ламалося через різні `st_dev` між `overlayfs`) пошук `vendor.qti.hardware.display.composer-service` виконується за `/proc/<pid>/cmdline`.
7. **Тиша в консолі:** вилучено автозапуск `berlin-boot-status.service`, `berlin-graphics-diagnostics.service`, `berlin-power-diagnostics.service` із `multi-user.target.wants`, щоб прибрати флуд на `/dev/ttyGS0`.
8. **Підтримка слота `b` (A/B дуалбут):** у `vendor-readonly` і `wifi-v26/firmware.sh` дозволено `androidboot.slot_suffix=_[ab]` замість жорсткого `_a` (монтування `vendor`/`firmware` залишається строго read-only).

### Образ кореня: `/data/linux/root_image.img` (32 GiB `ext4`)
- База: `v32` (`rootfs-api33.zip`), розширений до `32G` (`truncate` + `e2fsck -fy` + `resize2fs`).
- Патч образу: `inject-root-image.py` + пакет `berlin-fix_0.1_arm64.deb` (`build.py`).
- **`/usr/lib/berlin-guard/guard.py` (Варіант 2):** `sde27` (`userdata`) знаходиться на фізичному диску `sde`, тому `guard.py` перевіряє `w=0` на дисках `abcf` та `ro=1` на `sdd`, `sde2` (`persist`) і всіх EFS-розділах (`sdd14`, `sde12`, `sde13`, `sde14`), не вимагаючи `ro=1` для всього `sde`.
- **`berlin-mm-gps.py` (`99-berlin-zz-gps.conf`):** аналогічно виключено весь диск `sde` з `PROTECTED_DISKS` та `ALL_LUNS`, але збережено сувору перевірку `ro=1 w=0 sec=0` для `sdd14`, `sde12`, `sde13`, `sde14`, `sde2` і `sdd`. Ім'я drop-in `99-berlin-zz-gps.conf` обрано так, щоб перекривати старий `99-berlin-mm.conf` із `v32`.

---

## 2. Консоль налагодження

- Скрипт: `console-sync-fixed.py`
- Підключається **виключно** до Berlin CDC ACM (`0525:a4a7`, serial `berlin-ram-probe`), не чіпаючи сторонній `/dev/ttyACM0`.
- Перед синхронізацією надсилає `BERLIN_CONNECT\n` і відновлює налаштування `ttyGS0`.
- Перед кожною командою перевіряє інваріант EFS (`sdd14`, `sde12`, `sde13`, `sde14`: `writes=0`, `sectors=0`).

---

## 3. Bluetooth (cold boot + перемикач вимк/увімк)

Активні юніти після холодного старту:
- `berlin-bt-setup.service` (+ drop-in `berlin-bt-setup.service.d/10-startup-retry.conf`: `StartLimitIntervalSec=0`, `After=berlin-audio-early.service`, `Restart=on-failure`, `RestartSec=5s`) — `berlin-bt-setup.sh` чекає появи `/system/bin/init second_stage` до `30 с` (крок `0.5 с`, щоб не зривати `Requires=` для `berlin-bt-persistent` і `bluebinder` на старті), завантажує `hci_vhci.ko`, прокидає `btpower`/`btfmslim`/`ttyHS0`, монтує прошивки з `sdd16` (`bluetooth_a`) read-only у tmpfs, записує `berlin-bluetooth.xml`, робить `rfkill unblock bluetooth`.
- `berlin-bt-persistent.service` (копія в `power-fix/`) — запускає `android.hardware.bluetooth@1.0-service-qti` через `berlin-bt-hal.sh`. Встановлено `StartLimitIntervalSec=0`, `Restart=always`, `RestartSec=0.2`, а в `berlin-bt-hal.sh` перед запуском HAL виставляється `persist.vendor.service.bdroid.sibs false`.
- `bluebinder.service.d/99-berlin-bt.conf` — залежить від `berlin-bt-persistent.service`, вимикає стандартні `ExecStartPre`/`ExecStartPost`.
- `bluetooth.service` (`bluetoothd`) — піднімає `hci0` (`UP RUNNING PSCAN`, `Powered: yes`, `PowerState: on`).
- PulseAudio автоматично завантажує `module-bluetooth-policy`, `module-bluetooth-discover`, `module-bluez5-discover`.

> **Фікс повільного перемикання BT (14–17 с → ~1.3 с):** раніше Qualcomm SIBS (`persist.vendor.service.bdroid.sibs`) переводив UART у сон через ~1 с простою, і на `BluetoothHci::close()` HAL не міг розбудити SoC (`unable wake up SOC`, `SoC RFR high`), запускав SSR і вбивав сам себе. Із `persist.vendor.service.bdroid.sibs false` у `berlin-bt-hal.sh` закриття проходить чисто (`BluetoothHci::close, finish cleanup` за ~121 мс), а повторне ввімкнення `hci0` займає **`1.31–1.36 с`** без рестартів HAL (`NRestarts` не зростає). *(Для тестування через sysfs пам'ятати: `/sys/class/rfkill/rfkill*/state` приймає `0` = вимкнути/block, `1` = увімкнути/unblock.)*

*(Примітка: `berlin-bt-hal.service` залишено вимкненим/`inactive`, оскільки HAL запускає `berlin-bt-persistent.service`.)*

---

## 4. Живлення та усунення фризів (`power-fix/`)

### Фікс фризів, `powersave` і `crash_dump64` (`power-fix/`, `lag-fix/`)
Першопричини лагів (RAM при цьому вільна, `~5.2–5.3 GiB / 7.2 GiB`):
1. `mobile-power-saver` (`org.adishatz.Mps`) **ігнорував** `99-berlin-power.gschema.override` і все одно переводив усі 3 кластери CPU (`policy0/4/7`) у `powersave` (`300 МГц` / `691 МГц`) та заморожував app cgroups (`cgroup.freeze=1`, включно з `GNOME Settings` та екранною клавіатурою `OSK0`).
2. Race condition у `berlin-camera-supervisor.py`: `ensure_modules()` завершував очікування одразу після появи `video0`/`media0` (коли ще було 9 вузлів замість 34), через що `camera_provider` + `crash_dump64` падали по колу (189 рестартів, `load average > 4`).

Закріплені фікси:
- **Глобальне маскування `mobile-power-saver.service`:** `/etc/systemd/user/mobile-power-saver.service -> /dev/null` (плюс збережено `99-berlin-power.gschema.override` як запасний конфіг).
- **`berlin-cpu-governor.service` + `berlin-cpu-governor.sh`** (`Before=phosh.service display-manager.service`): виставляє `schedutil` на `policy0`, `policy4`, `policy7`.
- **Патчений `berlin-camera-supervisor.py`** (`SHA256SUMS`):
  - у `ensure_modules()` чекає стабілізації кількості вузлів `video4linux` + `media` (`>= 20` і 3 стабільні перевірки по `0.25 с`);
  - перед кожним перезапуском `camera_provider` повторно викликає `ensure_dev_nodes_and_dirs(android_root)`.
  - Результат перевірки: `ensured 34 camera/fastrpc device nodes`, `BERLIN_CAMERA_READY devices=2`, `NO_CRASH_DUMP`, `policy0/4/7=schedutil`, `FROZEN=NONE`.

---

## 5. Інші підсистеми на холодному старті

| Підсистема | Юніт / конфіг | Очікуваний стан |
| --- | --- | --- |
| EFS Guard | `berlin-efs-guard.service` | `active`, `sdd`/`sdd14`/`sde12..14`/`sde2`: `ro=1 w=0 sec=0` |
| Persist shadow | `berlin-persist-shadow.service` | `active` (адаптовано під записуваний `/data`) |
| Android LXC + HWC | `lxc@android.service`, `android-service@hwcomposer.service` | `active` |
| UI | `phosh.service` | `active` |
| Wi-Fi | `berlin-wifi.service` | `active`, `wlan0` `UP` |
| LTE / Модем | `berlin-netmgrd.service`, `ModemManager.service` (`berlin-mm-gps.py`) | `active`, `state: connected`, `access tech: lte`, `rmnet_data0` піднято |
| GPS | `geoclue.service`, `/etc/geoclue/conf.d/99-berlin-gps.conf` | `active` |
| Камера | `berlin-camera.service` | `active`, pre-systemd VINTF |
| Аудіо / Дзвінки | `berlin-audio-early.service`, `berlin-audio-persist.service` (`99-berlin-no-35mm.conf`, `audio_policy_configuration.xml`), `calls-daemon` (user), `callaudiod`, `99-berlin-calls.gschema.override` | `active`, `module-droid-card` (`rate=48000 voice_virtual_stream=true`), `autoload-plugins=['mm', 'sip']` (`libmm.so` завантажено), профілі `voicecall`, `output-earpiece`, `output-speaker` |

### Фікс GNOME Calls (`calls-fix/`)
У `10_droidian-phosh-default-settings.gschema.override` за замовчуванням стояло `autoload-plugins=['ofono', 'sip']`, через що дзвонилка не бачила `ModemManager` (`berlin-mm-gps.py`) і писала, що телефон не зареєстровано в мережі.
- `99-berlin-calls.gschema.override` (`/usr/share/glib-2.0/schemas/`): перекриває на `autoload-plugins=['mm', 'sip']` (`SHA256SUMS`).
- Після встановлення: `glib-compile-schemas --strict /usr/share/glib-2.0/schemas`, `gsettings reset org.gnome.Calls autoload-plugins`, перезапуск `calls-daemon.service`.
- Перевірка: у `/proc/<pid_gnome_calls>/maps` має бути `calls/plugins/provider/mm/libmm.so`.
- **Статус:** голосові дзвінки підтверджено користувачем на холодному старті (`працює`).

### Прискорення холодного старту LTE і звуку (`fast-boot/`)
Профілювання `systemd-analyze blame` і `journalctl -k -b -o short-monotonic` показало дві 60-секундні затримки через `/sys/class/firmware/timeout = 60`:
1. `yupik_ipa_fws.mdt` зависав у sysfs fallback до `t=61.07 с`, через що `berlin-netmgrd` 5 разів падав і піднімався аж на `65.43 с`.
2. `cs35l41-dsp1-spk-prot.wmfw` зависав у 60-секундному fallback, блокуючи `pulseaudio` (`berlin-audio-persist.service`: `71.48 с`, готовий на `79.67 с`).

Закріплені фікси в `fast-boot/` (`SHA256SUMS`):
- `berlin-fast-boot.service` + `berlin-fast-boot.sh`: знижує `/sys/class/firmware/timeout` до `5`, скасовує завислі ранні fallback-запити (`echo -1 > /sys/class/firmware/*/loading`) і створює symlink-и `cs35l41-dsp1-spk-*.{wmfw,bin}` у `/lib/firmware`.
- Оптимізований `berlin-netmgrd.sh`: чекає появи вузлів `ipa*` до `15 с` (крок `0.5 с`) замість миттєвого `exit 1`, скорочено паузи `sleep` (`3 → 0.5 с`, `1 → 0.3 с`).

Підтверджені результати холодного старту («до / після»):
| Метрика | До | Після |
| --- | --- | --- |
| `rmnet_ipa completed` | `61.66 с` | **`6.60 с`** |
| `berlin-netmgrd.service` | `65.43 с` (5 рестартів) | **`8.61 с`** (0 рестартів) |
| `berlin-audio-persist.service` | `71.48 с` (готовий на `79.67 с`) | **`15.30 с`** (готовий на `23.45 с`) |
| `ModemManager.service` | `68.08 с` (готовий на `76.77 с`) | **`28.44 с`** (готовий на `37.05 с`) |

### 144 Гц на першому холодному старті (`rate-fix/`)
Раніше `libberlin_rate.so` викликав `setActiveConfig(1) -> rc=0` (`144.00 Hz`), але `hwc2_compat_display_get_active_config()` одразу повертав кешовану структуру зі старим `vsync=20833333` (`48.00 Hz`).
- Патч у `berlin_rate.c` (`SHA256SUMS`): після успішного `setActiveConfig()` оновлює поле `vsyncPeriod` у поверненій структурі `HWC2DisplayConfig` на `best->period`.
- Зібраний `libberlin_rate.so` вшивається прямо в `berlin-dualboot-rw.img` через `patch-boot-rw-rootfs.py` (замінює копію в `berlin-v29-overlay/usr/local/lib/libberlin_rate.so`).
- Підтверджено на холодному старті без перезапуску `phosh`:
  `[berlin-rate] updated returned vsync 20833333 -> 6944444`, `Phoc: 144.00 Hz (vsync 6944444, ns)`, `refresh=144000`.

### Універсальна підтримка слотів A/B (`slot-b-fix/guard.py`)
Для запуску одного й того самого `berlin-dualboot-rw.img` та `root_image.img` на слоті `b`:
- `vendor-readonly` і `wifi-v26/firmware.sh` приймають `androidboot.slot_suffix=_[ab]`.
- У `guard.py` всередині `attach()` створюються RAM-loop аліаси для обох слотів: `fsg_a`/`fsg_b`, `modemst1_a`/`modemst1_b`, `modemst2_a`/`modemst2_b`, `fsc_a`/`fsc_b` → `../../sdd14`, `../../sde12`, `../../sde13`, `../../sde14` (`loop8..11`). Фізичні розділи (`sdd14`, `sdf14`, `sde12..14`, `sde2`) залишаються недоторканими (`w=0`, `sec=0`), а `wifi.py` не змінюється (SHA256-перевірка збережена).
- Підтверджено на чистому холодному старті слота `_b`: усі **18/18** сервісів `active`, `vendor.rmt_storage: 4 GPT partitions found`, `wlan0 UP` (`metric 600`), `144.00 Hz`, усі EFS-лічильники запису `w=0`.

### GPS на холодному старті (`gps-fix/`)
`geoclue` стартував раніше за `ModemManager`, через що падав із помилкою `Failed to connect to ModemManager: timed out (service_start_timeout=25000ms)`.
- Додано drop-in `99-berlin-gps.conf` у `/etc/systemd/system/geoclue.service.d/99-berlin-gps.conf`: `After=ModemManager.service` і `Wants=ModemManager.service`.

### Збереження годинника RTC офлайн (`rtc-fix/`)
Апаратний `rtc-pm8xxx` (`/sys/class/rtc/rtc0/since_epoch`) є read-only лічильником, який не скидається при вимкненні живлення, але рахує від епохи `1970-04-23`.
- Скрипт `berlin-rtc.sh` зберігає зміщення `offset = wall_epoch - rtc_epoch` у `/var/lib/berlin-rtc/offset` (атомарно через `tmp` + `mv`) і відновлює системний час UTC до запуску NTP/мережі.
- Юніти: `berlin-rtc.service` (`WantedBy=sysinit.target`, `restore` на старті та `save` на зупинці) + `berlin-rtc-save.timer` (`OnBootSec=2min`, `OnUnitActiveSec=30min`, захист від жорсткого перезавантаження).

### Переглядач фото (`photo-fix/`)
`Loupe` (`org.gnome.Loupe.desktop`) використовує `glycin-loaders` із пісочницею `bwrap`, що падає на ядрі Halium 5.4 із помилкою `DBus error: IO error: failed to read from socket` (самі JPEG-файли від камери цілі).
- Додано `mimeapps.list` у `/etc/xdg/mimeapps.list` (і дефолт для користувача `droidian`), який призначає `org.gnome.eog.desktop` (Eye of GNOME) для `image/jpeg`, `png`, `gif`, `webp`, `bmp`, `tiff`, `svg+xml`.

### Гучність гучномовця під час дзвінка (`audio-fix/`)
У стандартному `mixer_paths.xml` секція `voice-speaker` успадковувала тихі значення з `speaker` (`SPK Digital PCM Volume=721`, `SPK AMP PCM Gain=17`).
- `berlin-audio-check.service` перевіряє SHA256 еталонного `/usr/lib/berlin-audio/mixer_paths.xml` через `inputs.sha256`, тому еталон не змінюється.
- Скрипт `patch-voice-speaker.py` створює `/usr/local/share/berlin-voice/mixer_paths.xml` із підвищеним підсиленням у `<path name="voice-speaker">`: `SPK Digital PCM Volume=849` (+16 дБ) та `SPK AMP PCM Gain=19`.
- Drop-in `99-berlin-voice-speaker.conf` у `/etc/systemd/system/berlin-audio-persist.service.d/` підміняє `BindReadOnlyPaths` на `/usr/local/share/berlin-voice/mixer_paths.xml` (аналогічно до `99-berlin-no-35mm.conf`).

### SMS через QMI WMS (`sms-fix/berlin-mm-gps.py`)
Раніше `berlin-mm-gps.py` не експортував `org.freedesktop.ModemManager1.Modem.Messaging` та `Sms`, через що `mmcli` і `chatty` не бачили підтримки SMS.
- У `berlin-mm-gps.py` (базується на `gps/berlin-mm-gps.py` з RW-userdata інваріантами `PROTECTED_DISKS=("sdd",)`) додано:
  - Кодек 3GPP TS 23.040 PDU: GSM-7 (включно з розширеними символами `€{}`), UCS-2 (українська кирилиця), 8-бітні бінарні SMS, багаточастинні UDH (`0x00`/`0x08`) та алфавітно-цифрові імена відправників (`0xD0`, напр. `Kyivstar`).
  - QMI WMS клієнт (`svc=5`): `SET_EVENT_REPORT` (`0x0001`), `SEND_ACK` (`0x0040`), `LIST_MESSAGES` (`0x0031`, TLV `0x11` = GW), `RAW_READ` (`0x0022`), `RAW_SEND` (`0x0020`), `DELETE` (`0x0024`).
  - D-Bus інтерфейси `Modem.Messaging` (`List`, `Create`, `Delete`, `Added`, `Deleted`, `SupportedStorages=[1,2]`, `DefaultStorage=2`) і `Sms` (`Send`, `Store`, усі стандартні властивості). Логи не виводять номери телефонів чи текст повідомлень.

### Нативні GNOME Settings: частота екрана (`rate-set`) і розділ `zPuPe special` (`slot-switch/`, `settings-fix/`)
- `berlin-slot-switch` (`/usr/local/sbin/berlin-slot-switch`):
  - Підкоманди: `status [--json]`, `switch <a|b> [--dry-run|--apply] [--force] [--reboot]`, `mark-successful [--dry-run|--apply]`.
  - Реалізує точний алгоритм Qualcomm/Motorola UFS A/B (перевірено за дизасемблюванням `/android/vendor/bin/hw/android.hardware.boot-service.qti` [`libboot_control_qti`], `MotoBootModule.efi` [`MbmPkg/Core/Library/AbLib/ab.c`], `linux-msm/qbootctl` та логами завантажувача з `logfs`/`sde15`):
    - **Чому простий запис бітів атрибутів викликав бутлуп:** на Qualcomm/Motorola UFS другий етап завантажувача (`XBL`/`SBL1`) шукає `shrm`, `aop`, `devcfg`, `tz`, `cpucp`, `hyp`, `abl` **за 16-байтним `TYPE_GUID` у GPT** ще до запуску `MotoBootModule.efi`. На неактивному слоті всі 22 не-XBL A/B розділи мають заглушку `INACTIVE_TYPE_GUID` (`77036cd4-03d5-42bb-8ed1-37e5a88baa34`), а на активному — свої справжні `TYPE_GUID`. Якщо перемкнути лише `AB_FLAG` і `bBootLunEn` без обміну `TYPE_GUID`, `PBL` вантажить `xbl` з нового слота, а `SBL1` підтягує `shrm/aop/tz/hyp/abl` зі старого (`slot: _a/_b` → `Mismatching bootloader components`), після чого `MotoBootModule.efi` списує 7 спроб до авто-відновлення `AutoRecoverFromNonBootableAbSlot` (`SwapMultiSlotsGUID`).
    - **Обмін `TYPE_GUID` + `AB_FLAG` (`UPDATE_SLOT`):** для всіх 22 не-XBL пар (`shrm_a/b` на `sdb`↔`sdc` та всіх 21 `*_a/*_b` пар `aop..dtbo` включно з GPT-записом `fsg_a/b` на `sdd`↔`sdf`, без жодного запису в LBA даних розділів) обмінюються байти `[0:16]` (`active_guid` ↔ `77036cd4-03d5-42bb-8ed1-37e5a88baa34`), на цільовому слоті байт `54` (`AB_FLAG`) виставляється в `0x3F` (`AB_SLOT_ACTIVE_VAL`: `prio=3, active=1, tries=7, successful=0, unbootable=0`, зберігаючи байт `55` `0x10`/`0x00`), а на неактивному слоті скидається біт `0x04` (`&= ~0x04`).
    - **Обробка `xbl` / `xbl_config`:** їхні `TYPE_GUID` однакові на обох слотах і не обмінюються; перемикається лише біт `0x04` (`0x10c4` активний / `0x10c0` неактивний, ідентично до `fastboot set_active`), а активний LUN задається через `bBootLunEn` (`1` = `_a`/`LUN1`, `2` = `_b`/`LUN2`).
  - Безпека: ексклюзивний lock (`/run/berlin-slot-switch.lock`), повна валідація primary + backup GPT (CRC32 + байтове порівняння масивів записів), сувора перевірка незмінності байтів `[16:54]` і `[55:128]` кожного запису та нульового перетину з усіма розділами (особливо EFS `sdd14`/`sdf14`), попередня перевірка читання `/sys/class/bsg/ufs-bsg0` до запису GPT, резервні копії GPT у `/var/lib/berlin-slot-switch/gpt-backup-<disk>.bin` (`fsync`), тимчасовий `BLKROSET=0` → запис → `BLKROSET=1` на `sdd`, а також автоматичний відкат усіх змінених GPT у разі помилки запису `bBootLunEn`.
- `berlin-boot-success.service` (`/etc/systemd/system/berlin-boot-success.service`):
  - Запускається після успішного старту `phosh.service` і викликає `berlin-slot-switch mark-successful --apply`, виставляючи біт `AB_PARTITION_ATTR_BOOT_SUCCESSFUL` (`0x40`) на всіх 22 A/B розділах поточного активного слота (запобігає відкату слота завантажувачем після 7 перезавантажень Droidian; на наступних завантаженнях працює в режимі 0 записів).
- Polkit `org.berlin.zpupe.policy`: дозволяє активній локальній сесії запускати `/usr/local/bin/rate-set` та `/usr/local/sbin/berlin-slot-switch` через `pkexec`.
- Патч `zpupe-gnome-control-center.patch` для Droidian `gnome-control-center` (`64a9027`, гілка `group/101/updates`):
  - У **Displays**: вибір частоти `48/60/90/120/144 Hz` через `pkexec /usr/local/bin/rate-set <hz> --apply` із діалогом підтвердження.
  - Новий розділ **`zPuPe special` → `A/B Switching`** (між `Bluetooth` та `Appearance`): показує активний слот (`A`/`B` + `boot_lun_enabled`) та перемикає слот із підтвердженням (без авто-ребута, з ручним перезавантаженням).

### Автояскравість (`als-fix/`)
На `berlin` датчик освітленості `stk3a5x` працює через Qualcomm ADSP SSC (`QMI_SNS_CLIENT_SVC`, `svc=400`), а стоковий Android HAL `android.hardware.sensors-service.multihal` є AIDL (несумісний із HIDL-only `sensorfwd`).
- `berlin-persist-shadow.py`: додатково копіює `sensors/` (калібрування `stk3a5x_0*` та `sensors_list.txt`) із read-only `sde2` (`persist`) у RAM `tmpfs` (`size=32M`, `/mnt/vendor/persist/sensors/`), зберігаючи суворі інваріанти `ro=1 w=0 sec=0` на `sdd14`, `sde12..14`, `sde2` і нульову дельту записів по `sda..sdf` під час роботи скрипта.
- `berlin-sscrpcd.sh` + `berlin-sscrpcd.service`: прокидає `/dev/adsprpc-smd` і `/dev/adsprpc-smd-secure` у LXC Android і запускає `/vendor/bin/sscrpcd sensorspd`, після чого ADSP завантажує конфіги `stk3a5x_0_always.json`.
- `berlin-sensors-proxy.py` + `berlin-sensors-proxy.service`: напряму читає калібровані значення `ambient_light` (lux) із QMI `svc=400` (`AF_QIPCRTR`, `msg_id=512/514` із `fixed32 msg_id`, індикація `0x0021`, `client_proc_type=APSS`) і публікує стандартний D-Bus інтерфейс `net.hadess.SensorProxy` для `gsd-power`. Датчик вмикається лише за наявності активного `ClaimLight()` (при старті потоку скидається `first_sample_sent`, deadband `max(0.5, 5%)`).
- `99-berlin-defaults.gschema.override`: задає криву `ambient-brightness-points` для `stk3a5x` (`{0: 8, 10: 18, 40: 32, 120: 48, 300: 65, 800: 82, 2500: 100}`, `ambient-light-max=2500`, `ambient-enabled=true`), бо дефолтна крива `{0: 12, 1500: 19, ...}` майже не змінює яскравість у приміщенні.
- Конфліктуючі `iio-sensor-proxy.service` та `sensorfwd.service` вимкнено й замасковано.
- **Сумісність перевірок запису з `berlin-boot-success.service`:** оскільки `berlin-boot-success.service` один раз після свіча слота оновлює біт `ok=True` у GPT на `sdc`/`sdf`, перевірки `ALL_LUNS` у `berlin-persist-shadow.py`, `berlin-mm-gps.py` і `guard.py` переведено на **дельту** від базового знімка (при цьому абсолютні `ro=1 w=0 sec=0` на `sdd14`, `sde12..14`, `sde2`, `ro=1` на `sdd` та `w=0 sec=0` на `sdf14` залишаються строго обов'язковими).

### Приховування зайвих аудіопотоків і портів (`audio-fix/`)
За замовчуванням у PulseAudio показувалися зайві віртуальні потоки (`sink.deep_buffer`, `sink.fake.sco`, `source.fake.sco` і їхні monitor-и) та неіснуючі порти `module-droid-card` (`Line Out`, `Dock Headset`, `HDMI Out`, `Proxy`, `BT SCO*`, `USB*`, `Built-In Back Mic`, `FM tuner`).
- `gen-pulse-audio-policy.py`: генерує `/etc/pulse/berlin-audio-policy.xml` із `/usr/local/share/berlin-voice/audio_policy_configuration.xml` (еталонні XML для Android HAL не змінюються), видаляючи `<mixPort name="deep_buffer">`, неіснуючі `devicePort`, відповідні `route` та згадки у `sources` (`AttachedDevices`: лише `Earpiece`, `Speaker`, `Telephony Tx`, `Built-In Mic`, `Telephony Rx`).
- `arm_droid_card_custom.pa` (`/etc/pulse/arm_droid_card_custom.pa`): завантажує `module-droid-card rate=48000 voice_virtual_stream=true config=/etc/pulse/berlin-audio-policy.xml` (без `options=output_deep_buffer=false`, оскільки `module-droid-card.so` у `pulseaudio-modules-droid-modern 14.2.103` не приймає ключ `options` у `valid_modargs`).
- `patch-default-pa.py`: створює `/etc/pulse/default.pa` як звичайний файл із `/usr/lib/pulseaudio-config-droid/default.pa.droid`, коментуючи лише застарілі Ubuntu Touch заглушки `sink.fake.sco` і `source.fake.sco`. Bluetooth A2DP/HFP (`module-bluez5-discover`) і USB-C ALSA (`module-udev-detect`) збережено.
- **Результат після перезапуску `berlin-audio-persist.service` і `callaudiod`:**
  - Sinks: лише `sink.primary_output` (порти: `output-parking`, `output-earpiece`, `output-speaker`; активний `output-speaker`).
  - Sources: лише `sink.primary_output.monitor` і `source.primary_input` (порти: `input-parking`, `input-builtin_mic`; активний `input-builtin_mic`).
  - Усі профілі `droid_card.primary` (`default`, `voicecall`, `voicecall-record`, `communication`, `ringtone`, `off`) збережено; `callaudiod` відповідає на `SpeakerState`.

### Автоповорот екрана (`als-fix/berlin-sensors-proxy.py`)
У той самий демон `berlin-sensors-proxy.py` додано підтримку акселерометра (`accel`, QMI `svc=400`, `SNS_MSG_STD_SENSOR_CONFIG=513`, `5 Гц`) із незалежним сокетом:
- Узагальнено пошук SUID (`_resolve_suid`) для `ambient_light` і `accel`, та парсер векторів `_extract_sensor_vectors` (ігнорує одночислові ODR-події на кшталт `[26.0]`).
- Потік `accel` запускається лише за наявності активних клієнтів `ClaimAccelerometer()` (із очищенням через `NameOwnerChanged` і `ReleaseAccelerometer()`).
- Розрахунок `AccelerometerOrientation` (`normal`, `left-up`, `right-up`, `bottom-up`): flat deadzone `horiz < 4.5` (та фільтр `|g| >= 8.5` при початковому читанні, щоб уникнути хибного `right-up` на першому нестабілізованому семплі `z=7.437`), гістерезис `1.35×` та дебаунс `0.25 с`.
- Перевірено на телефоні: `HasAmbientLight=true`, `HasAccelerometer=true`, `AccelerometerOrientation="normal"`, `LightLevel=156.82`, EFS `ro=1 w=0 sec=0`.

### Кнопка пропозиції повороту в стилі Android (`rotate-button-fix/`, `settings-fix/`)
Коли автоповорот заблоковано (`orientation-lock=true`) і екран розблоковано, при повороті пристрою знизу зліва на **2 секунди** з'являється кругла кнопка (48×48, `GtkLayerShell.Layer.OVERLAY`) для застосування нової орієнтації.
- `zpupe-rotate-button.py` (`/usr/local/libexec/zpupe-rotate-button.py`, GTK3 + `GtkLayerShell 0.1` + `gi.require_version("Gdk", "3.0")` + `cairo`):
  - Підписується на `ClaimAccelerometer()` лише коли `orientation-lock=true` і екран не заблоковано (`org.gnome.ScreenSaver`), звільняє акселерометр при розблокуванні автоповороту, блокуванні екрана або виході.
  - Прозоре коло без квадратного фону: очищення вікна через `cairo.OPERATOR_SOURCE`, `border-radius: 9999px`, без `box-shadow` і фону `window.background`.
  - Порівнює `AccelerometerOrientation` із поточним `Transform:` вбудованого екрана через `wlr-randr` (`zwlr_output_manager_v1`, оскільки `phosh` ігнорує Mutter `ApplyMonitorsConfig` при `orientation-lock=true`) і по натисканню виконує `wlr-randr --output <name> --transform <normal|90|180|270>` (мапа: `left-up → 90`, `bottom-up → 180`, `right-up → 270`, `normal → normal`).
  - Кнопка завжди прикріплена до одного фізичного кута пристрою (нижній лівий при стандартному вертикальному положенні): `GtkLayerShell` anchor/margin динамічно перераховуються під поточний `transform` (`normal`: `BOTTOM+LEFT`, `90`: `TOP+LEFT`, `180`: `TOP+RIGHT`, `270`: `BOTTOM+RIGHT`).
  - Плавна поява та зникнення за `0.25 с` (60 fps `GLib.timeout_add` + `smoothstep` через `btn.set_opacity()`).
  - Тактильний відгук при натисканні через `feedbackd` (`org.sigxcpu.Feedback.TriggerFeedback`, подія `button-pressed`).
- `zpupe-rotate-button.service` (`/etc/systemd/user/zpupe-rotate-button.service`): увімкнений для `graphical-session.target`.
- Залежності: `libgtk-layer-shell0`, `gir1.2-gtklayershell-0.1`, `python3-gi-cairo`, `wlr-randr`.
- У `zpupe-gnome-control-center.patch` додано окремий підрозділ **`zPuPe special` → `Rotation Button`** (`AdwNavigationPage`, як `A/B Switching`) із описом і перемикачем **`Enable Rotation Button`** (`AdwSwitchRow`), який керує `systemctl --user enable/disable --now zpupe-rotate-button.service`. `gnome-control-center` перезібрано на телефоні з рідними прапорцями Droidian (`-Ddroidian=true -Dprivileged_group=sudo -Dlocation-services=enabled`).

### Датчик наближення (`berlin-sensors-proxy.py`)
У `berlin-sensors-proxy.py` додано підтримку датчика наближення (`proximity`, QMI `svc=400`, `SNS_MSG_ON_CHANGE_CONFIG=514`, подія `SNS_MSG_PROXIMITY_EVENT=769`) на незалежному `AF_QIPCRTR` сокеті:
- `_resolve_suid` шукає `proximity` разом із `ambient_light` і `accel`.
- `_extract_proximity_events` розбирає `msg_id=769` (поле `1`, varint: `1` = `near`, `0`/відсутнє = `far`).
- Потік запускається лише за наявності активних клієнтів `ClaimProximity()` (очищення через `ReleaseProximity()` та `NameOwnerChanged`). При зупинці потоку `ProximityNear` скидається у `false`, щоб клієнти не залипали у стані `near`.
- Експортуються властивості `HasProximity` (`true`) та `ProximityNear` (`false`/`true`), які напряму використовує `phosh` (`PhoshProximity`) під час дзвінків.
- Перевірено на телефоні: `berlin-sensors-proxy` `active`, `HasProximity=true`, `ProximityNear=false`, `ClaimProximity()`/`ReleaseProximity()` і автоочищення при виході клієнта працюють без помилок, EFS `ro=1 w=0 sec=0`.

### 5.14. Сканер відбитків (`goodix_fod_mmi` + QSEECom + Gatekeeper + `droidian-fpd`)
- **Драйвер ядра:** `goodix_fod_mmi.ko` (зібраний під `5.4.302-moto+`, без залежності від `mmi_relay`), встановлюється в `/usr/local/lib/modules/goodix_fod_mmi.ko`. Після `insmod` реєструється `/sys/class/goodix_fp/goodix_fp` (динамічний `major:minor`).
- **QSEECom та крипто-служби (`qseecomd`):**
  - `qseecomd` скидає привілеї з `root` на `1000:1000` (`system`), тому вузли `/dev/{qseecom,smcinvoke,ufs-bsg,0:0:0:49476,goodix_fp,uinput}` (створюються динамічно в mount ns `lxc@android` за `/sys/class/.../dev`) та каталоги `/data/vendor/*` отримують `chown 1000:1000` і `chmod 0660`.
  - `LD_PRELOAD=/data/vendor/qsee-stubs/libssd.so:/data/vendor/qsee-stubs/libberlin_rpmb_bootdev.so` (вихідний код шимів у `usr/local/src/berlin-qsee-stubs/`):
    - `libssd.so` — заглушка `ssd_init_service/start/close`, щоб не чіпати сирий розділ `ssd` (`sde1`).
    - `libberlin_rpmb_bootdev.so` — перехоплює `readlink("/dev/block/bootdevice")` → `/dev/block/platform/soc/1d84000.ufshc`, не ламаючи наявну теку `/dev/block/bootdevice/by-name` (`modemst1/fsg/fsc`). Завдяки цьому працює **справжній `librpmb.so`** (`Listener ID = 8192`, `ret = 0`).
  - Усі QSEECom listener-и стартують успішно (`vendor.sys.listeners.registered = true`).
  - `keymaster64` TA (`TA API 4.1`, `TA 4.558`) та `goodixfp` TA (`app_id = 5`, `goodix_3658DN3`, `ta_ver=sw04`) завантажуються чисто, `get_key_from_keymaster` повертає `rsp.status:0x0`.
  - **Ініціалізація спільного HMAC-ключа Keymaster 4.1 (`libberlin_km_init.so`, вихідний код `km_init.c`):** перед запуском `gatekeeper@1.0-service-qti` супервізор одноразово запускає `android.hardware.keymaster@4.1-service-qti` із `LD_PRELOAD=libberlin_km_init.so`, перехоплюючи `registerAsService` і викликаючи `get_hmac_sharing_parameters` + `compute_shared_hmac` (64-байтна структура QTI).
  - **Обхід use-after-free у Halium `libbiometry_fp_api.so` (`libberlin_gk_fix.so`, вихідний код `gk_handle_fix.c`):** колбек `enroll` у `libbiometry_fp_api.so` викликає `setToExternal()` (`mOwnsBuffer = 0`) на буфер відповіді HIDL від `IGatekeeper::enroll()`, тому під час `IGatekeeper::verify()` вказівник уже зіпсований — Gatekeeper повертає `-30`, а `droidian-fpd` падає з SIGSEGV. `libberlin_gk_fix.so` кешує валідний 58-байтний handle на `enroll()` і при `-30` повторює `verify()` із ним, отримуючи валідний 69-байтний `HardwareAuthToken` (`rc=0`).
- **Перевірено `Enroll`/`Abort` через D-Bus:** `Enroll` повертає `0`, `BERLIN_GK_FIX` отримує 69-байтний HAT (`rc=0`), Goodix TA приймає команду (`ta execution succeed`), `droidian-fpd` залишається `active`.
- **HAL та VINTF:**
  - Маніфести `version="5.0"` у `/var/lib/lxc/android/berlin-vintf/manifest/`: `android.hardware.biometrics.fingerprint@2.1-service.berlin.xml` та `android.hardware.gatekeeper@1.0-service-qti.xml` (потрібен холодний старт, щоб `hwservicemanager` їх прочитав).
  - Супервізор `/usr/local/libexec/berlin-fingerprint-supervisor.py` та юніт `berlin-fingerprint.service` (`Type=notify`, `start_new_session=True` + `os.killpg`, EFS `ro=1` guard, `PATH=/vendor/bin:/system/bin` всередині `nsenter`, збереження калібрування/стану з `tmpfs` `/android/data/{vendor/tzstorage,vendor/gf_data,vendor/.fps,misc/qsee,vendor_de}` у `/var/lib/berlin-fingerprint/` зі збереженням власника і прав).
- **Інтеграція Droidian:**
  - Drop-in `/etc/systemd/system/droidian-fpd.service.d/99-berlin-hybris.conf` (`After=/Wants=berlin-fingerprint.service` + `HYBRIS_LD_LIBRARY_PATH`).
  - `droidian-fpd.service` (`org.droidian.fingerprint`, база `/var/lib/droidian-fpd/100000/fingerprints.db`) та `fpd-unlockd.service` у статусі `active`.
- **Перевірено на телефоні (холодний старт Slot B):** `goodix_fod_mmi` завантажено (refcount `3`), `berlin-fingerprint.service`, `droidian-fpd.service`, `fpd-unlockd.service` — `active`, `setActiveGroup` і `enumerate_cb` пройшли, `org.droidian.fingerprint` зареєстровано на system D-Bus, EFS `sdd/sdd14/sde12..14/sde2` — `ro=1 w=0 sec=0`, `sdf14` — `w=0 sec=0`.
- **Підтверджено користувачем:** жива реєстрація відбитка в Налаштуваннях та розблокування працюють; зашифровані шаблони (`finger_0_0.so`, `finger_0_0_bak.so`, `auth_token_0.so`, власник `system:system`) і `/var/lib/droidian-fpd/100000/fingerprints.db` автоматично збережені в `/var/lib/berlin-fingerprint/vendor_de/100000/fpdata/`.

### 5.X Пробудження подвійним дотиком (DT2W — `touchscreen_mmi` + `stmicro_mmi`)
- **Overlay:** `droidian/dualboot/overlay/{usr/local/libexec/berlin-dt2w.py,etc/systemd/system/berlin-dt2w.service,usr/share/dbus-1/system-services/org.droidian.MobileSettings.service,usr/share/glib-2.0/schemas/99-berlin-dt2w.gschema.override,usr/local/sbin/berlin-power-wake}`.
- **Важлива особливість драйвера:**
  - `/sys/class/touchscreen/primary/double_tap_enabled` керує бітом `0x02` (**одиночний** тап `0x19`) — його **не** використовуємо.
  - `gesture_store` у `touchscreen_mmi` парсить десятковий **`%d`** (`idx = (val >> 4) - 1`, `enable = val & 1`, таблиця `[0x01, 0x02, 0x04]`). Справжній double-tap (`0x04`, `GEST_ID_DOUBLE_TAP = 0x05`) вмикається записом **`49`** (`0x31`) і вимикається **`48`** (`0x30`) у `/sys/class/touchscreen/primary/gesture` (читання повертає `supported_gesture_type`, тобто `00`, а не поточну маску).
  - При увімкненому біті `0x04` `ts_mmi_queued_stop` переходить у `Gesture mode` замість `Deepsleep mode`, і `stmicro_mmi` вмикає `enable double gesture mode` (`enter in gesture mode !`).
  - Під час подвійного дотику `fts_gesture_event_handler` (`double tap !`) передає **`KEY_WAKEUP` (`143`)**, який `phoc` нативно обробляє (`Keycode 143 pressed. is_wakeup=1`) і вмикає дисплей за ~17 мс.
- **Сервіс та інтеграція з Налаштуваннями GNOME:**
  - `/usr/local/libexec/berlin-dt2w.py` + `berlin-dt2w.service` (`enabled`, `After=dbus.service`, `Before=phosh.service`): при старті застосовує збережений стан із `/var/lib/berlin-dt2w/enabled` (за замовчуванням увімкнено) і реалізує system D-Bus бекенд `org.droidian.MobileSettings` (`/org/adishatz/MobileSettings`, метод `Set(s, v)`).
  - `/usr/share/dbus-1/system-services/org.droidian.MobileSettings.service`: D-Bus-активація `berlin-dt2w.service` замість штатного `/usr/sbin/mobile-settings` (який не знає про Motorola `touchscreen_mmi`).
  - `/usr/share/glib-2.0/schemas/99-berlin-dt2w.gschema.override`: вмикає `touchpanel-double-tap-available=true` і `touchpanel-double-tap=true` (після `glib-compile-schemas`), відкриваючи нативний перемикач **Налаштування → Дисплеї → Double tap wake up**.
  - `/usr/local/sbin/berlin-power-wake`: додатково слухає `KEY_DT2W = 709` (`0x2c5`, fallback для подвійного тапу через `input3` `"double-tap"`) і визначає вимкнений екран насамперед через `/sys/class/backlight/panel0-backlight/bl_power` (із fallback на лог `phoc`).
- **Перевірено на телефоні:** `berlin-dt2w.service` і `berlin-power-wake.service` — `active`; `mobile-settings.service` автоматично синхронізує `touchpanel-double-tap=True` через D-Bus; D-Bus `Set false → 48` переводить панель у `Deepsleep mode`, `Set true → 49` — у `Gesture mode` (`enable double gesture mode`); `dmesg` фіксує `[ FTS ] fts_gesture_event_handler: double tap !`, `phoc` — `Keycode 143 pressed. is_wakeup=1` → `set_power_mode: enable 1`; EFS `sdd/sdd14/sde12..14/sde2` — `ro=1 w=0 sec=0`, `sdf14` — `w=0 sec=0`.
- **Підтверджено користувачем:** пробудження подвійним дотиком і перемикач **Double tap wake up** у Налаштуваннях працюють стабільно.

### Апаратний скріншот (`Vol- + Power`) і затримка скріншота меню живлення (`screenshot-fix/`)
- **Апаратний скріншот (`Vol- + Power`):**
  - `berlin-hwkeys.py` (`/usr/local/libexec/berlin-hwkeys.py`) + `berlin-hwkeys.service` (`enabled`, `active`): перехоплює `qpnp_pon` (`event0`) через `EVIOCGRAB` і прокидає звичайні події `KEY_POWER` / `KEY_VOLUMEDOWN` через віртуальний `uinput`-пристрій `berlin-hwkeys-uinput` (`ID_INPUT=1`, `ID_INPUT_KEY=1`, без `ID_INPUT_KEYBOARD=1`, щоб не ховалась екранна клавіатура).
  - Оскільки `/dev` змонтований як звичайний `tmpfs`, скрипт сам створює `/dev/input/eventN` через `os.mknod` із групою `input` (`0660`) і викликає `udevadm trigger --action=add`.
  - При одночасному натисканні `Vol-` (`114`) і `Power` (`116`) у вікні `150 мс` (коли підсвітка активна, `bl_power == 0`) гасить обидві кнопки й надсилає `KEY_LEFTSHIFT + KEY_SYSRQ` (`<Shift>Print`) для нативного скріншота Phosh без вимкнення екрана чи зміни гучності.
- **Затримка скріншота з меню живлення Phosh:**
  - `berlin-phosh-screenshot-delay.c` компілюється в `/usr/local/lib/libberlin_phosh_screenshot_delay.so` (`-shared -fPIC -O2`, `gio-2.0`, `-ldl`) і підключається через `/etc/systemd/user/mobi.phosh.Shell.service.d/90-berlin-screenshot-delay.conf` (каталог `0755`).
  - Перехоплює `g_action_map_add_action_entries` лише в процесі `/usr/libexec/phosh` (і видаляє себе з `LD_PRELOAD`, щоб дочірні процеси її не успадковували): для дії `screenshot` у меню живлення спочатку одразу закриває меню через `power.toggle-menu`, а через `400 мс` викликає оригінальний обробник скріншота.
- **Підтверджено користувачем:** обидва способи скріншота (`Vol- + Power` та меню живлення без самого меню на знімку) працюють ідеально.

### Заборона автозавершення PulseAudio за idle-таймаутом (`audio-no-exit-idle/`)
- **Проблема:** при перезапуску `phosh` усі клієнти на кілька секунд відключались, через що PulseAudio завершувався з кодом `0` за дефолтним `exit-idle-time = 20`, а `berlin-audio-persist.service` не мав `Restart=` і не піднімався назад.
- **Фікс:**
  - `/etc/pulse/daemon.conf.d/99-berlin-no-exit-idle.conf`: `exit-idle-time = -1` (підтверджено через `pulseaudio --dump-conf`).
  - `/etc/systemd/system/berlin-audio-persist.service.d/99-berlin-restart.conf`: `Restart=always`, `RestartSec=2`.
- **Перевірено:** `berlin-audio-persist.service` `active`, `Restart=always`, `RestartUSec=2s`, `sink.primary_output` присутній (`IDLE`).

### Waydroid (Android 13 + апаратне прискорення Adreno 642L) (`waydroid-fix/`)
- **Пакети:** `waydroid` (`1.5.4`), `waydroid-system` (`13.0.0+lineage20250809`), `waydroid-vendor-33` (`13.0.0+lineage20250809`), `waydroid-sensors`, `python3-gbinder` (образи у `/usr/share/waydroid-extra/images/`).
- **Підготовка вузлів і фільтр `/vendor` (`berlin-waydroid-prep.sh` + `berlin-waydroid-prep.service`):**
  - Оскільки `/dev` — звичайний `tmpfs`, створює `/dev/loop-control`, вільні `/dev/loop2..7`, `loop12..15` (не чіпаючи `loop0`, `loop1`, `loop8..11`), `/dev/fuse`.
  - Алокує окремі `binderfs`-вузли `/dev/binderfs/anbox-{binder,hwbinder,vndbinder}` (`0666`, symlink `/dev/anbox-*`), щоб не перетинатися з Halium `lxc@android`.
  - **Фільтрація Android 17 `/vendor` для `HALIUM_13`:** хостовий `/vendor` (Android 17 / API 36) містить `132` (`lib64`) і `85` (`lib`) перекритих VNDK v33 / `/system` бібліотек, що спричиняло дублювання `libhidlbase.so` у linker-namespace, `isHostHwBinder`/`libapexsupport.so` помилки та краші `memtrack`/`keymaster`. `berlin-waydroid-prep.sh` монтує RAM-backed `overlayfs` у `/run/berlin-waydroid-vendor` (`lowerdir=/vendor`, whiteout списки `/etc/berlin-waydroid/vndk-whiteout-{lib64,lib}.list`, залишаючи хостовий `libc++.so`, потрібний для `_ZNSt3__122__libcpp_verbose_abortEPKcz` у `mapper@4.0-impl-qti-display.so`).
  - `berlin-waydroid-container.py` + drop-in `/etc/systemd/system/waydroid-container.service.d/90-berlin-vendor-filter.conf` перенаправляють `vendor_extra` у `/run/berlin-waydroid-vendor`.
- **Мережа (`usr/local/share/berlin-waydroid/waydroid-net.sh`, встановлюється через `dpkg-divert`):** обгортка над `/usr/lib/waydroid/data/scripts/waydroid-net.sh.distrib`, яка додає `|| true` до правила `-j CHECKSUM --checksum-fill` (у ядрі `5.4` вимкнено `CONFIG_NETFILTER_XT_TARGET_CHECKSUM`).
- **Сумісність `init` (`graphics-init.rc`):** `/var/lib/waydroid/overlay/graphics-init.rc` імпортує стандартні `/system/etc/init/hw/init.rc` та теки `init`, бо ядро передає `androidboot.init_rc=/graphics-init.rc` (для Halium `lxc@android`).
- **Обхід `/droidian/root/` у `zygote64` (`usr/local/src/berlin-waydroid/berlin-readlink-fix.c` + `init.zygote64_32.rc`):** після `unshare(CLONE_NEWNS)` у `zygote64` `d_path()` повертає `/droidian/root/...` для відкритих раніше fd, через що `FileDescriptorTable` вбивав `system_server`. Zero-dependency `-nostdlib` `LD_PRELOAD` бібліотека `/var/lib/waydroid/overlay/system/lib64/libberlin_readlink_fix.so` (`readlink`/`readlinkat`/`__readlink_chk`/`__readlinkat_chk`) обрізає провідний `/droidian/root`.
- **Перевірено на телефоні (`HALIUM_13`):**
  - `waydroid status`: `Session: RUNNING`, `Container: RUNNING`, `Vendor type: HALIUM_13`, `sys.boot_completed=1`.
  - `dumpsys SurfaceFlinger`: **`GLES: Qualcomm, Adreno (TM) 642L, OpenGL ES 3.2 V@0530.54`**.
  - `surfaceflinger`, `composer@2.1`, `configstore@1.1`, `keymaster@4.0`, `gatekeeper@1.0`, `audio.service`, `audioserver`, `zygote64`, `system_server`, `com.android.systemui`, `com.android.launcher3` працюють; `ping` до зовнішнього хосту — `0% loss`.
  - Halium `lxc@android` (`RUNNING`), усі сервіси хосту (`active`), `sink.primary_output`, захист EFS `sdd/sdd14/sde12..14/sde2` (`ro=1 stat=0/0`), `sdf14` (`0/0`).
- **Відомі дрібниці:** 32-бітний `zygote` (secondary) один раз логує `trace_marker` (64-бітний `zygote64` і всі 64-бітні додатки працюють чисто).
- **Агресивне автоприсипляння (`berlin-waydroid-autofreeze`) та вимкнення `com.android.nfc`:**
  - `com.android.nfc` вимкнено всередині Waydroid (`pm disable-user --user 0 com.android.nfc`), щоб прибрати фоновий цикл перезапусків кожні 5 с.
  - `usr/local/src/berlin-waydroid/berlin-waydroid-autofreeze.c` (+ `wlr-foreign-toplevel-management-unstable-v1.xml`) компілюється в `/usr/local/libexec/berlin-waydroid-autofreeze` (`wayland-client` + `gio-2.0`) і запускається user-юнітом `/etc/systemd/user/berlin-waydroid-autofreeze.service` (`enabled`, ~1.2 MiB RAM, 0% CPU).
  - Повністю event-driven: слухає `zwlr_foreign_toplevel_manager_v1` (вікна `app_id='Waydroid'`) і `org.gnome.ScreenSaver` (`ActiveChanged`). Через **5 с** у фоні / при блокуванні екрана викликає `id.waydro.ContainerManager.Freeze()` (`cgroup.freeze=1`, CPU падає з `18.7%` до **`0.00%`**); при поверненні у вікно Waydroid миттєво викликає `Unfreeze()`.
- **Апаратне відеодекодування/кодування Qualcomm Venus (`c2.qti.*`):**
  - **Вузли та прошивка:** `berlin-waydroid-prep.sh` створює `/dev/video32` (`81:0`, декодер) та `/dev/video33` (`81:1`, енкодер) з правами `0666` (для `mediacodec`), а `berlin-waydroid-container.py` прокидає у `config_nodes`: `/dev/video32`, `/dev/video33`, `/vendor/lib -> vendor_extra/qc2_lib` (`rbind,ro,optional`) і `/android/vendor/firmware_mnt -> vendor/firmware_mnt` (`rbind,ro,optional`, щоб ядро підтягнуло `vpu20_1v.mdt` прямо з простору імен Waydroid).
  - **Ізольований стек 32-бітних A17 Codec2 бібліотек:** хостовий `/vendor/bin/hw/vendor.qti.media.c2@1.0-service` та `libqcodec2_*.so` (`Android 30`) лінкуються проти хостових `/vendor/lib/libcodec2_vndk.so` та `libcodec2_hidl@1.0.so` (`Android 37`), які мають лише 2 розбіжності з Waydroid A13 LL-NDK: `DT_NEEDED: libapexsupport.so` (0 імпортованих символів) і `memset_explicit@LIBC_U`. Zero-dependency ARM32 `-nostdlib` заглушка `usr/local/src/berlin-waydroid/berlin-qc2-apexsupport-stub.c` (+ `berlin-qc2-apexsupport.map`) збирається в `/var/lib/waydroid/overlay/vendor/lib/qc2/libapexsupport.so` (експортує `memset_explicit@@LIBC_U`), а wrapper `/var/lib/waydroid/overlay/vendor/bin/hw/vendor.qti.media.c2@1.0-service` запускає бінарник із `LD_LIBRARY_PATH=/vendor/lib/qc2:/vendor_extra/qc2_lib` без змін `vndk-whiteout-lib.list`.
  - **Конфіги, VINTF і QTI `mapper@4.0`:**
    - `berlin-waydroid-prep.sh` (`umask 0022`) синхронізує з хостового `/vendor/etc/` у `/var/lib/waydroid/overlay/vendor/etc/`: `seccomp_policy/codec2.vendor.{base,ext}-arm.policy`, `video_system_specs.json`, `media_yupik_v1/video_system_specs.json`, `media_codecs_performance_yupik_v1.xml`, та генерує `media_codecs_yupik_v1.xml` зі збереженням усіх програмних `<Include>` (`media_codecs_google_audio/telephony/video.xml`, `media_codecs_ffmpeg.xml`).
    - `/var/lib/waydroid/overlay/vendor/etc/vintf/manifest/vendor.qti.media.c2@1.0.xml` реєструє `android.hardware.media.c2@1.0::IComponentStore/default`.
    - `/var/lib/waydroid/overlay/vendor/etc/vintf/manifest/vendor.qti.mapper4-passthrough.xml` (`version="1.0"`) та симлінки `/vendor/lib/hw/android.hardware.graphics.mapper@{3,4}.0-impl-qti-display.so -> /vendor_extra/lib/hw/...` дозволяють хостовому `libhidlbase.so` у `media.hwcodec` імпортувати QTI графічні буфери через `mapper@4.0` (у межах `sphal`).
    - Властивості `_yupik_v1` (`vendor.media.target_variant`, `ro.media.xml_variant.codecs`, `ro.media.xml_variant.codecs_performance`, `vendor.media.system.build_codename=13`) додані у `waydroid.cfg` та автоматично гарантуються у `waydroid_base.prop`.
  - **Перевірено на телефоні:**
    - `vendor-qti-media-c2-hal-1-0` стартує автоматично (`running`, `mediacodec`), `lshal` показує `android.hardware.media.c2@1.0::IComponentStore/default` поруч із `software`.
    - `dumpsys media.player`: **`c2.qti.avc.decoder`**, `.low_latency`, `.secure`, **`c2.qti.hevc.decoder*`**, **`c2.qti.vp9.decoder*`**, **`c2.qti.mpeg2.decoder`**, **`c2.qti.avc.encoder`**, **`c2.qti.hevc.encoder*`**, **`c2.qti.heic.encoder`** плюс програмні `c2.android.aac/opus/av1/vp8`.
    - Реальне відтворення `1080p H.264` (`Gallery3D` / `NuPlayer` → `c2.qti.avc.decoder` → `/dev/video32`): `vpu20_1v.mdt` успішно стартує (`subsys-pil-tz ... venus: Brought out of reset`), **`frames:31 frames_dropped:0`**, `Work-Rate: 60.03 fps`, `error:-1`, `msm_vidc: h264d` відкрито/закрито чисто; `Adreno (TM) 642L`, `berlin-waydroid-autofreeze`, Halium `lxc@android` і захист EFS (`sdd/sdd14/sde12..14/sde2` `ro=1 stat=0/0`, `sdf14` `0/0`) збережені.
- **Фікс крашу `phoc`/Phosh під час 4K-відео (`usr/local/src/berlin-waydroid/berlin-hwc-inhibit-fix.c` + `var/lib/waydroid/overlay/system/etc/init/init.waydroid.rc`):**
  - **Причина:** під час відтворення 4K YouTube (`c2.qti.vp9.decoder` працював стабільно `25–41 fps`, `338.5 MB` буферів) Android викликав `WaydroidWindow::setIdleInhibit("Waydroid", true/false)` >100 разів/с, через що `hwcomposer.waydroid.so` створював і знищував `zwp_idle_inhibitor_v1` щокадру та влаштовував шторм `gsd-screensaver: Inhibit/UnInhibit`, поки `phoc` не падав.
  - **Рішення:** freestanding ARM64 `-nostdlib -mno-outline-atomics` `LD_PRELOAD`-бібліотека `/var/lib/waydroid/overlay/vendor/lib64/libberlin_hwc_inhibit_fix.so` (підключається в `/var/lib/waydroid/overlay/system/etc/init/init.waydroid.rc` для `service vendor.hwcomposer-2-1`, резолвить реальні символи статично злінкованого `libwayland-client` у `hwcomposer.waydroid.so` через `dl_iterate_phdr()` + `PT_DYNAMIC`). Перехоплює `wl_proxy_marshal_array_constructor_versioned`, `wl_proxy_destroy` та `wl_display_flush`, кешує активний `zwp_idle_inhibitor_v1` для поверхні й відкладає `destroy` на `3 с` після останнього `true`.
  - **Перевірено:** `libberlin_hwc_inhibit_fix.so` завантажено в `android.hardware.graphics.composer@2.1-service` (`/proc/<pid>/maps`), `vendor.hwcomposer-2-1` і `vendor-qti-media-c2-hal-1-0` — `running`, `SurfaceFlinger` (`Adreno (TM) 642L`), `com.android.nfc` вимкнено (`disabled-user`).

### Швидкий холодний старт LTE / SMS / Voice (<= 3 с після Phosh)
- **Проблема:** раніше `berlin-netmgrd.sh` чекав появи `wlan0` (`+12.3 с`), а `berlin-mm-gps.py` мав послідовний `wait_for_iface("rmnet_data0")` перед `ensure_ready()`, фіксовані `sleep(1.5)` / `sleep(5.0)` та 5-секундний `poll_loop` під час пошуку мережі — через це `qrtr0` активувався лише на `40.20 с` (`+16.91 с` після `Phosh ready` на `23.29 с`).
- **Рішення:**
  - `droidian/overlay/usr/local/libexec/berlin-netmgrd.sh`: прибрано очікування `wlan0` (чекає лише `subsys5/state == ONLINE`), крок опитування `subsys5`, Android `init second_stage` та вузлів `ipa*` зменшено до `0.2 с`, прибрано фінальний `sleep 0.5`.
  - `droidian/overlay/usr/local/libexec/berlin-mm-gps.py`:
    - `wait_for_iface("rmnet_data0")` (`0.15 с` опитування) і `ensure_ready()` запускаються паралельно через `asyncio.gather()`.
    - В `ensure_ready()` прибрано `sleep(1.5)` / `sleep(5.0)` (опитування QRTR і DMS кожні `0.2 с`), а очікування UIM коректно чекає появи `aid0` і переходу `gwp=0x0000, app0_state=7` (одноразовий `0x0038` після появи `aid0`).
    - Перед експортом `org.freedesktop.ModemManager1` додано коротке очікування (до `6 с`, крок `0.2 с`) до `registered && ps_state == MM_PS_ATTACHED`, щоб `NetworkManager` не спалював усі спроби автопідключення на неготовому модемі.
    - В `start_pdn()` замість `sleep(1.5)` виставлено короткий settle-delay `0.8 с` (потрібен Android `netmgrd`, який через ~120 мс після `WDS START` скидає `rmnet_data0`) + опитування `GET_CURRENT_SETTINGS` кожні `0.15 с`.
    - В `poll_loop()` при незареєстрованому модемі інтервал опитування скорочено з `5.0 с` до `0.5 с`.
- **Результат на чистому холодному старті:**
  | Етап | До | Після | Відносно `Phosh ready` |
  | --- | ---: | ---: | ---: |
  | `rmnet_data0` в IPA | `31.37 с` | **`18.62 с`** | `-4.67 с` |
  | `Phosh ready` | `23.29 с` | `23.29 с` | `0.00 с` |
  | `ModemManager` (LTE `state=8`, Voice, SMS/WMS) | `38.27 с` | **`23.05 с`** | **`-0.24 с`** |
  | `bearer connected` (`rmnet_data0`) | `40.10 с` | **`24.24 с`** | **`+0.96 с`** |
  | `NetworkManager` `qrtr0` activated (LTE Інтернет) | `40.20 с` | **`24.70 с`** | **`+1.41 с`** |
  | `wlan0` activated | `33.35 с` | **`32.95 с`** | — |
- **Перевірено на телефоні:** `rmnet_data0` активний з IPv4 і `default` маршрутом, `ping` через `rmnet_data0` (`2/2`, `0% loss`, `20.6 ms`), `mmcli -m 0` (`connected`, `lte`, `home`, `attached`), усі 9 основних сервісів `active`, EFS `sdd/sdd14/sde12..14/sde2` (`ro=1 w=0 sec=0`), `sdf14` (`0/0`).

### Мікрофон Bluetooth HFP через SLIMbus (`bt-hfp-mic`)
- **Проблема:** гарнітура з підтримкою HFP (`0000111e`) без HSP (`00001108`) не працює з `pulseaudio 14.2` без `org.ofono.HandsfreeAudioManager` (`backend-ofono.c`), а сам `ofono.service` замасковано через конфлікт із `berlin-mm-gps.py`. Крім того, Qualcomm `WCN6750` маршрутизує SCO через **SLIMbus** (`bt_fm_slim`: `SLIM_7_TX` / `SLIMBUS_7_RX`), а запис SCO-пакетів у HCI через `bluebinder` підвішував `hci0` (`Connection timed out (110)`).
- **Рішення:**
  - `droidian/overlay/etc/dbus-1/system.d/berlin-hfp-ag.conf`: D-Bus політика, що дозволяє `droidian` і групі `audio` звертатися до `org.ofono.HandsfreeAudioManager` / `HandsfreeAudioCard` (при цьому справжній `ofono.service` лишається `masked`).
  - `droidian/overlay/usr/local/libexec/berlin-hfp-ag.py`: мінімальний HFP AG демон (BlueZ `Profile1` `0000111f`, SLC AT-обробник CVSD 8 кГц, `Type="gateway"`, `CardAdded` із затримкою `400 мс` для уникнення гонки з `bluez_card`, повернення `Connect()` до доставки `NewConnection` для уникнення 25-секундного D-Bus deadlock).
  - **`SLIMBusSCOBridge`:** тримає `BTPROTO_SCO` відкритим **без** запису пакетів у HCI (щоб `hci0` не зависав), вмикає `BT SampleRate=KHZ_8`, `MultiMedia1 Mixer SLIM_7_TX=1` (мікрофон) та `SLIMBUS_7_RX Audio Mixer MultiMedia2=1` (динамік гарнітури), мостить 8 кГц s16le mono двонаправлено (`arecord -D hw:0,0` ↔ `aplay -D hw:0,1` ↔ `AF_UNIX, SOCK_SEQPACKET` сокет PulseAudio `bluez_source`/`bluez_sink.<MAC>.headset_head_unit`, 48-байтові фрейми, неблокуючий запис у `aplay`). При відключенні або поверненні на `a2dp_sink` чисто закриває `arecord`/`aplay` і скидає обидва мікшери в `0`.
  - `droidian/overlay/etc/systemd/system/berlin-hfp-ag.service` (`enabled` у `multi-user.target.wants`).
- **Перевірено на телефоні (живий запис + холодний старт):**
  - A/B-тест SLIMbus `SLIM_7_TX`: без SCO — `32000` байт (`nonzero=0, peak=0, rms=0.0`); із відкритим `BTPROTO_SCO` — `48000` байт (`nonzero=6759, peak=15, rms=2.2`).
  - End-to-end через `parec -d bluez_source.<MAC>.headset_head_unit`: **`63840` байт (`3.99 с`, `31920` семплів, `nonzero=12260, peak=794, rms=27.7`)**, `tx_bytes=80928`, повернення на `a2dp_sink` чисте, `hci0` залишається повністю чутливим.
  - Холодний старт: `berlin-hfp-ag`, `berlin-audio-persist`, `bluebinder`, `bluetooth`, `ModemManager` (`connected / lte / attached`), `NetworkManager`, `phosh`, `lxc@android` — `active`; `ofono.service` — `masked`; `HandsfreeAudioAgent registered: codecs=[1]`; EFS `sdd/sdd14/sde12..14/sde2` (`ro=1 w=0 sec=0`), `sdf14` (`0/0`).
  - **Фікс зникнення `headset-input` і скидання `headset_head_unit` у `Profile: off` при видаленні сторонніх BLE-пристроїв (`libbluez5-util.so`):** дизасемблювання `/usr/lib/pulse-14.2/modules/libbluez5-util.so` (`14.2-2+droidian4`) показало баг у `device_unlink_cb` (`0x9660`): функція не перевіряє `d == card->transport->device` і безумовно викликає `0x967c: bl 0x9548` (`hf_audio_agent_card_removed`) при видаленні **будь-якого** стороннього BLE-пристрою (`InterfacesRemoved`), через що активний HFP-потік падав у `Profile: off` (на динамік/мікрофон телефону).
    - `droidian/overlay/usr/local/libexec/berlin-patch-bluez5-util.py`: запустіть після розгортання — перевіряє 16-байтну послідовність за зміщенням `0x9670` і замінює `0x967c` (`97ffffb3`) на `nop` (`d503201f`) у копії `/usr/local/lib/berlin-pulse/libbluez5-util.so` (оригінал від `dpkg` не змінюється). Справжні відключення гарнітури штатно обробляє `berlin-hfp-ag` через `CardRemoved` (`0xa608`).
    - `droidian/overlay/etc/systemd/system/berlin-audio-persist.service.d/99-berlin-zz-hfp-fix.conf`: підміняє бібліотеку через `BindReadOnlyPaths=`.
    - Стрес-тест (видалення стороннього BLE посеред 6-секундного запису + відтворення `440 Гц`): `Active Profile: headset_head_unit` та `headset-input: available` не скинулись, **`STRESS_PCM bytes=95856 (5.99 с) nonzero=11511 peak=2257 rms=112.3`**, `tx_bytes=112800, rx_bytes=112896`, чисте повернення на `a2dp_sink`, обидва мікшери `off,off`, EFS `ro=1 w=0 sec=0`.
  - **Автоповернення `a2dp_sink` при перемиканні мікрофона на вбудований (`A2DPAutoRestore`):** вибір вбудованого мікрофона в Налаштуваннях змінював лише `Default Source` на `source.primary_input`, залишаючи `bluez_card` у `headset_head_unit` (`8 кГц` моно). Додано легкий event-driven потік (`pactl subscribe`, `Event 'change' on server`, затримка `0.3 с`, захист активних профілів дзвінка `voicecall`/`communication` та активного запису `source-output`), який автоматично перемикає `bluez_card` назад на `a2dp_sink`. Перевірено наживо: перемикання на BT-мік тримає `headset_head_unit`, повернення на `source.primary_input` автоматично повертає `Active Profile: a2dp_sink`, `Default Sink: bluez_sink.<MAC>.a2dp_sink`, обидва мікшери `off,off`, `headset-input` лишається доступним.

### Ізоляція Gatekeeper RPMB (`uid=0` → `32011`)
- **Проблема:** Slot A (Android) та Slot B (Droidian) ділять апаратний RPMB. Коли `droidian-fpd` реєстрував відбиток у Droidian, він викликав `Gatekeeper::enroll(uid=0)` і перезаписував апаратний запис Gatekeeper для `uid=0` в RPMB — після цього Android відхиляв правильний PIN (`KeymasterUtils: rsp_header->status: -38`).
- **Рішення:** у `droidian/overlay/usr/local/src/berlin-qsee-stubs/gk_handle_fix.c` (`libberlin_gk_fix.so`, zero-dependency `-nostdlib`, `NEEDED: NONE`) перехоплено всі 8 методів `GatekeeperHalDevice`:
  - `enroll`, `verify`, `delete_user`, `enroll_legacy`, `verify_legacy`, `delete_user_legacy` перемаплюють `uid < 1000` → `32011U` (`DROIDIAN_GK_UID`);
  - `delete_all_users` і `delete_all_users_legacy` перенаправляються на `delete_user(32011)` / `delete_user_legacy(32011)`, щоб слот Android `uid=0` ніколи не можна було затерти.
  - Збережено кешування handle для обходу `rc == -30` у `libbiometry_fp_api.so` (під перемапленим `muid`).
- **Перевірено на телефоні:** `berlin-fingerprint` та `droidian-fpd` — `active`, `libberlin_gk_fix.so` завантажено в `android.hardware.gatekeeper@1.0-service-qti`, `IGatekeeper/default` та `IBiometricsFingerprint/default` доступні через `binder-wait`, EFS `sdd/sdd14/sde12..14/sde2` (`ro=1 w=0 sec=0`), `sdf14` (`ro=0 w=0 sec=0`).
- **Порядок налаштування відбитків у dual-boot (підтверджено на залізі):** на Qualcomm Keymaster 4.1 TA (`TA 4.558`) виклик `Gatekeeper::enroll()` змінює стан спільного апаратного RPMB навіть при `uid=32011`, тоді як щоденне завантаження та розблокування вже зареєстрованим відбитком (`authenticate()`) не змінюють RPMB. Тому правильний порядок налаштування: (1) зняти PIN/відбиток в Android → (2) зареєструвати відбитки в Droidian → (3) поставити PIN і відбиток в Android. Після цього обидві ОС без проблем перемикаються й розблоковуються своїми відбитками/PIN.

### Waydroid: фонове аудіо, стабільність hwcomposer і GAPPS
- **Фонове аудіо та автофриз (`berlin-waydroid-autofreeze.c`, `berlin-waydroid-container.py`, `berlin-waydroid-autofreeze.service`):**
  - Event-driven моніторинг PulseAudio у поєднанні зі станом екрана (`SetDisplayAwake`) дозволяє контейнеру Waydroid відтворювати аудіо у фоні після перемикання на інший додаток або вимкнення екрана без передчасного заморожування.
  - Автоматичний фриз спрацьовує через `15 с` простою після boot grace-періоду, а `Unfreeze` автоматично будить дисплей (`CanAutoFreeze` перевіряє відсутність активного аудіо).
- **Стабільність hwcomposer (`berlin-hwc-inhibit-fix.c` → `libberlin_hwc_inhibit_fix.so`):**
  - 3-секундний debounce для `idle_inhibitor` (фікс шторму інхібіторів на 4K відео).
  - Виправлено краш `configureRpcThreadpool`, deadlock у `keyboard_handle_enter` (Watchdog) та UAF у `xdg_toplevel_handle_close`.
- **GAPPS / 32-bit zygote (`berlin-readlink-fix.c`, `init.zygote64_32.rc`):**
  - Обхід проблем 32-бітного zygote при використанні образу LineageOS GAPPS (`HALIUM_13`).
- **Додатково:** сервіси `waydroid-notification-server.service` і `waydroid-notification-client.service` замасковані (`masked`).

### Swap: 4 GiB ZRAM (`lz4`, prio 100) + 8 GiB `/swapfile` (prio 10)
- **Проблема:** `Swap: 0` призводив до спрацьовування OOM-кілера (зокрема прибив `WebExtensions` у Firefox на ~2.75 GiB RAM).
- **Рішення:**
  - `droidian/dualboot/overlay/usr/local/libexec/berlin-swap-setup.sh`: завантажує `/usr/lib/berlin/zram.ko` (зібраний під `5.4.302-moto+`, оскільки `/vendor/lib/modules/zram.ko` має несумісний vermagic `5.4.302-moto-g8e2cde396d48`), вручну створює `/dev/zram0` через `mknod` за `/sys/block/zram0/dev` (оскільки udev не створює вузол автоматично на `tmpfs`), налаштовує `4 GiB` `lz4` (`prio 100`) і активує `/swapfile` (`8 GiB`, `prio 10`).
  - `droidian/dualboot/overlay/etc/systemd/system/berlin-swap.service` (`enabled` і `active`).
  - `droidian/dualboot/overlay/etc/sysctl.d/99-berlin-swap.conf`: `vm.swappiness=80`, `vm.page-cluster=0`.
- **Перевірено на телефоні:** `/proc/swaps` показує `/dev/zram0` (`4194300` KiB, prio `100`) і `/swapfile` (`8388604` KiB, prio `10`), `lsmod` бачить `zram`, EFS `writes=0`.

### Flatpak + апаратний Adreno 642L OpenGL ES
- **1. Відсутній `/dev/full` (блокер `bwrap --dev /dev`):**
  - `droidian/dualboot/overlay/etc/tmpfiles.d/99-berlin-dev-full.conf`: `c /dev/full 0666 root root - 1:7`.
  - Застосовується через `systemd-tmpfiles --create` (і в boot-режимі `--prefix=/dev --create --boot`), повертає `ENOSPC` (`errno 28`).
- **2. Витік `HYBRIS_EGLPLATFORM=null` із `phosh.service`:**
  - `/etc/systemd/system/phosh.service.d/60-berlin-hybris.conf` (потрібний для `phoc`) передавав `HYBRIS_EGLPLATFORM=null` у сесію користувача та Flatpak.
  - `droidian/dualboot/overlay/var/lib/flatpak/overrides/global`: виставляє `HYBRIS_EGLPLATFORM=wayland` та `EGL_PLATFORM=wayland` глобально для Flatpak без змін у `phosh.service`.
- **3. Несумісність Desktop GL запитів та `glGetGraphicsResetStatus()` у `libhybris` + Adreno 642L:**
  - `droidian/dualboot/overlay/usr/local/src/berlin-flatpak/berlin_egl_gles_fix.c` → `libberlin_egl_gles_fix.so` (встановлено в `/var/lib/flatpak/extension/org.freedesktop.Platform.GL.hybris/aarch64/1.4/lib64/` і `/usr/lib/aarch64-linux-gnu/`, підключено через `LD_PRELOAD` у `/usr/lib/flatpak-hybris/flatpak-hybris.sh`):
    - `eglChooseConfig`: підміняє `EGL_OPENGL_BIT (0x08)` на `EGL_OPENGL_ES2_BIT (0x04)` (Adreno 642L через `libhybris` віддає 72 конфіги лише з `0x45`: `ES1|ES2|ES3`).
    - `eglBindAPI`: fallback `EGL_OPENGL_API` → `EGL_OPENGL_ES_API`.
    - `eglCreateContext`: прибирає десктопні атрибути й обмежує версію контексту до GLES 3.2 (фікс `0x3009` при запиті OpenGL `4.3`).
    - `eglGetProcAddress`: перехоплює `glGetGraphicsResetStatus*` і повертає `0` (`GL_NO_ERROR`), бо `libhybris`/Adreno повертав сміттєве значення (`0x8450e680`), що викликало фейковий `QRhiGles2: Context is lost.`.
    - Підтримує `BERLIN_EGL_TRACE=1` для діагностики; у штатному режимі без лог-спаму.
- **Перевірено на телефоні:** `bwrap` повертає `BWRAP_OK`, `org.gnome.Calculator` та `io.github.kukuruzka165.materialgram` запускаються в Phosh на апаратному `Adreno 642L OpenGL ES 3.2` (`Renderer: [QRhi] (Window)`). Деталі по конкретних додатках — у `per-ap-guide.md`.

### On-screen keyboard (`phosh-osk-stub`): Ukrainian layout
- **Cause:** `org.gnome.desktop.input-sources sources` contained `[('xkb', 'ua+winkeys'), ('xkb', 'us')]`. `phosh-osk-stub` 0.47.0 only bundles `/mobi/phosh/osk-stub/layouts/ua.json` (`layout-id: "ua"` in `/usr/share/phosh-osk-stub/layouts.json`), so it logged `Failed to load osk layout for xkb:ua+winkeys` and ignored the variant, leaving only `us`.
- **Fix:**
  - Set `gsettings set org.gnome.desktop.input-sources sources "[('xkb', 'us'), ('xkb', 'ua')]"`.
  - Installed `hunspell-uk` (`1:25.2.3-1`, `/usr/share/hunspell/uk_UA.{aff,dic}`) for Ukrainian completion.
- **Verified:** `phosh-osk-stub` reloaded live (`Adding osk for layout 'xkb:ua'`, `Using 12x4 layout, 4 layers`), `hunspell-uk` files present, EFS `writes=0`.

### Idle power, thermal, and daemon stability fixes
- **Root causes:**
  1. `berlin-wifi-autoconnect` spawned 2 `nmcli` subprocesses per second (7,200/hr), keeping `NetworkManager` (3.1% avg / 1.5% live), `dbus-daemon` (2.5% avg / 1.5% live), `polkitd` (0.5% live), and itself (0.3% avg / 0.5% live) active during idle.
  2. Halium `lxc@android` init restarted 4 vendor services every 5s (~3,668 restarts in 77m, including 917 `vendor.keymaster-4-1` SIGABRT tombstones), even though `berlin-fingerprint.service` and `berlin-camera.service` already supervise those HALs.
  3. `mmsd-tng.service` looped on SIGSEGV against placeholder config (`CarrierMMSC=http://mms.invalid`, `MMS_APN=apn.invalid`). Editing `~/.mms/modemmanager/mms` directly does not persist because `AutoProcessOnConnection=true` is rewritten while `chatty` is running.
  4. `berlin-audio-persist.service` uses `BindsTo=user@32011.service lxc@android.service` with `WantedBy=multi-user.target`, so it remained `inactive` after a `user@32011.service` restart.
- **Changes:**
  - `droidian/overlay/usr/local/sbin/berlin-wifi-autoconnect`: event-driven GLib/Gio D-Bus listener on `org.freedesktop.NetworkManager` (`WirelessEnabled`, `ActiveConnection` on `wlan0`, `NameOwnerChanged`).
  - `droidian/dualboot/overlay/usr/lib/droid-vendor-overlay/etc/init/{qseecomd.rc,vendor.qti.hardware.qseecom@1.0-service.rc,android.hardware.keymaster@4.1-service-qti.rc,android.hardware.camera.provider@2.4-service_64.rc}`: `disabled` + `override` + `*_HYBRIS_DISABLED` path suffix, matching `init.time_daemon_disabled.rc`.
  - `droidian/dualboot/overlay/etc/systemd/user/mmsd-tng.service.d/10-berlin-no-invalid-mms.conf`: `ExecCondition` that skips launching `mmsd-tng` while placeholder `mms.invalid` or `apn.invalid` entries remain in `%h/.mms/modemmanager/mms`. Real carrier MMS configuration activates automatically; QMI WMS SMS is unaffected.
  - `droidian/dualboot/overlay/etc/systemd/system/user@32011.service.d/50-berlin-audio-persist.conf`: adds `Wants=berlin-audio-persist.service` with no ordering cycles, so `berlin-audio-persist.service` recovers automatically after `user@32011.service` restarts.
- **Verified metrics (USB charging):**
  - Idle CPU: `us=1.9% sy=0.9% id=96.7%` -> `us=0.3-1.0% sy=0.7-1.7% id=96.8-98.5%`.
  - Screen-off idle: `gpuclk=315 MHz`, `gpu_busy=0%`, battery current `+88.8 mA` (charging), battery temp `28.0C`, skin `27.0C`, CPU zones `34.1-36.8C`, GPU zones `34.5C`.
  - `NetworkManager`, `dbus-daemon`, `polkitd`, `berlin-wifi-autoconnect` live CPU: `1.5% / 1.5% / 0.5% / 0.5%` -> `0.0% / 0.0% / 0.0% / 0.0%` (`berlin-wifi-autoconnect` used `241 ms` total over 25 min; radio off/on reconnected cleanly).
  - Crash/restart journal rate: ~48/min plus tombstones and `mmsd-tng` SIGSEGV loop (`NRestarts=70`) -> `0` (`Result=exec-condition`, `NRestarts=0`, zero `crash_dump64`, zero OOM kills, only `lxc.payload.waydroid` frozen).
  - Audio: `berlin-audio-persist.service` active with `sink.primary_output` and `source.primary_input` (`s16le 2ch 48000Hz`).
  - Notes: `berlin-phosh-session` keeps `G_MESSAGES_DEBUG=all` (~3.1 MB in 13m in `/tmp/berlin-phoc.log`, left unchanged because `berlin-power-wake` uses it as fallback). Pre-existing unrelated failed units: `android_boot_completed.service`, `berlin-usb-gadget.service` (ACM fallback), `lxc-net.service`, `nfcd.service`.

### 144Hz across Firefox, GTK 4, and DPMS wake
- **Audit:**
  - `phoc` / HWC2 / panel: `libberlin_rate.so` switches `cfg=0` (48Hz) to `cfg=1` (144Hz, `6944444 ns`). `wlr-randr` reports `1080x2400 px, 144.000000 Hz (current)` and `/sys/class/drm/sde-crtc-0/vsync_event` stays at `6.94 ms` (143.8-144.1 Hz) across `PowerSaveMode 1->0` wake cycles. `es2gears_wayland` reaches `142.7-143.8 fps`. Do not use `wlr-randr --output HWCOMPOSER-1 --off`, as it crashes `phoc`; use `PowerSaveMode` instead.
  - Firefox 158.0.1: `/usr/lib/firefox/defaults/pref/hybris-gpu.js` set `layers.acceleration.disabled=true`, causing emulated Wayland frame callbacks at 16-20 ms (~60Hz) and limiting rAF to `48.9 fps` (`med=17.00 ms`).
  - Host GTK 4.18.4: must remain on stock `GSK_RENDERER=gl` (`/etc/profile.d/zz-gnome-vars.sh`). Pixel captures via `zwlr_screencopy_manager_v1` confirmed that `GSK_RENDERER=ngl` on GTK 4.18.4 + Adreno 642L `libhybris` renders only the solid dark gray clear color `#262222` (`38,34,34`) in `gnome-software` and `gnome-clocks` (tested with `HYBRIS_EGLPLATFORM=null`, `wayland`, and without `libglesshadercache.so`).
  - Flatpak / Qt6: `org.gnome.Calculator` and `io.github.kukuruzka165.materialgram` run on `org.gnome.Platform/aarch64/51` with hardware `Adreno 642L OpenGL ES 3.2`. `hwcomposer.waydroid.so` derives vsync dynamically from `wl_output.mode` `refresh_mHz` (`6944444 ns` at 144Hz).
- **Changes:**
  - `droidian/dualboot/overlay/usr/lib/firefox/defaults/pref/zz-berlin-144hz.js`: sets `layers.acceleration.disabled=false`, `gfx.webrender.all=true`, `widget.wayland.vsync.enabled=false`, `layout.frame_rate=144`.
  - `droidian/overlay/usr/local/bin/rate-set`: keeps `pref("layout.frame_rate", ...)` in `zz-berlin-144hz.js` synchronized (`$hz`, or `-1` on `reset`).
  - `droidian/dualboot/overlay/usr/local/libexec/berlin-display-tune.sh` and `droidian/dualboot/overlay/etc/systemd/system/berlin-display-tune.service` (`After=berlin-cpu-governor.service phosh.service`, `PartOf=phosh.service`, `WantedBy=multi-user.target phosh.service`): pins all `phoc` threads to Cortex-A78 cores `4-7` (`taskset -acp 4-7`) and tunes `policy4`/`policy7` `schedutil` (`up_rate_limit_us=500`, `down_rate_limit_us=20000`, `hispeed_load=65`, `hispeed_freq=1651200/1766400`), leaving `policy0`, `scaling_min_freq`, and the `schedutil` governor untouched.
  - `zzz-berlin-display.sh` and `99-berlin-display.conf` were removed so login shells, `systemd --user`, and autostart GTK4 apps (`gnome-software`, `gnome-clocks`, `chatty`, `gnome-calls`) stay on `GSK_RENDERER=gl`.
- **Verified:**
  - Firefox rAF increased `48.9 -> 83.4-102.3 fps` (`med=17.00 -> 7.18-7.20 ms`) with panel `measured_fps` at `113.8 fps` during animation and `0.0 fps` at idle.
  - Real libadwaita scroll (`AdwApplicationWindow`, `AdwHeaderBar`, `AdwPreferencesPage`, 40 `AdwActionRow` widgets with `GtkSwitch`, vsync ON, `GSK_RENDERER=gl`): improved from `59.5 fps` (`med=15.31 ms`) before tuning to `107.4 fps` panel (`frame_count:108`, `med=7.56 ms`, `p10=7.24 ms`, `p90=9.89 ms`) with `berlin-display-tune.service`.
  - Pixel verification (`zwlr_screencopy_manager_v1`, `135x300`, center 70% body): `gnome-software` (`uniq=1119 body_uniq=1041`), `gnome-clocks` (`uniq=201 body_uniq=143`), `gnome-control-center` (`uniq=188 body_uniq=134`), and Flatpak `org.gnome.Calculator` (`uniq=125 body_uniq=64`) all rendered cleanly.
  - Idle after scroll: panel `0.0 fps`, `gpuclk=315 MHz`, `scaling_min_freq=300000/691200/806400`, battery temp `27.0C`. Two `PowerSaveMode 1->0` cycles preserved `144.000000 Hz` (`vsync 6944444 ns`). `mmsd-tng.service` stayed `inactive` (`Result=exec-condition`, `NRestarts=0`), `NO_CRASH_DUMP`, and EFS `sdd`, `sdd14`, `sde12`, `sde13`, `sde14`, `sde2` remained `ro=1 w=0 sec=0`.

### Session GUI relaunch and Polkit / `pkexec` authorization
- **Cause:** `pkexec` (`-rwsr-xr-x root:root`), `polkit-agent-helper-1`, `polkitd`, `packagekit`, `sudo` membership, and the Phosh Polkit agent were all healthy, but restarting `gnome-software`, `gnome-clocks`, `chatty`, and `gnome-calls` directly from a root console placed them in root cgroup `0::/` (`sessionid=4294967295`). Without a login session, `polkitd` denied `org.freedesktop.packagekit.package-remove`, `system-sources-refresh`, and `org.freedesktop.Flatpak.app-uninstall`.
- **Fix:** Always relaunch session GUI apps via `systemd-run --user` (helper: `droidian/dualboot/relaunch-user-apps.sh`) so they run inside `user@32011.service/app.slice/` with stock Debian/Droidian Polkit rules unchanged. Cold boot already launches these apps inside `user@32011.service`.
- **Verified:** All 4 apps run inside `user@32011.service/app.slice/` with `GSK_RENDERER=gl`. `pkcheck` against `gnome-software` returned `rc=0` for `org.freedesktop.Flatpak.app-uninstall` and `org.freedesktop.packagekit.system-sources-refresh`, and triggered the Phosh password prompt (`rc=124` on 2s timeout) for `org.freedesktop.packagekit.package-remove --allow-user-interaction`. `mmsd-tng.service` stayed `inactive` (`Result=exec-condition`, `NRestarts=0`), and EFS `sdd`, `sdd14`, `sde12`, `sde13`, `sde14`, `sde2` remained `ro=1 w=0 sec=0`.

### Display scale freeze fix and stale PulseAudio socket cleanup
- **Scale freeze root cause (`libwlroots.so.12a`):** `phoc` calls `wlr_output_commit_state()` with `committed=0x3c`; unchanged bits are cleared to `0x10` (`WLR_OUTPUT_STATE_SCALE`) before calling `hwcomposer` `output_commit()`, and `output->frame_pending` is then unconditionally set to `true`. `hwcomposer` `output_commit()` only calls `hwc_schedule_frame()` (arming `timerfd`) for `BUFFER` (`0x01`), `committed == 0`, or `TRANSFORM` (`0x20`), not for `SCALE` (`0x10`). When the display is idle, `frame_pending` stays stuck at `1` and output freezes at `0.0 fps` on any scale until `PowerSaveMode 1->0` or a transform change re-arms the timer.
- **Scale fix changes:**
  - `droidian/dualboot/overlay/usr/local/src/berlin-scale-fix/berlin_scale_fix.c` (compiled with `berlin_rate.c` into `/usr/local/lib/libberlin_rate.so`, without patching system `.so` files): hooks `wlr_output_commit_state()` and, on non-buffer commits on an enabled `hwcomposer` output with `frame_pending` set, calls `output->impl->commit(output, &empty_state)` (`committed == 0`) to arm `timerfd`.
  - `droidian/dualboot/overlay/usr/local/libexec/berlin-scale-fix-install.sh` and `droidian/dualboot/overlay/etc/systemd/system/berlin-scale-fix.service` (`Before=phosh.service`, atomic `tmp` + `mv` from `/usr/local/lib/libberlin_rate.scale-fix.so`): keeps the updated `libberlin_rate.so` in place even when `berlin-v29-overlay` runs on cold boot.
- **Stale PulseAudio socket fix:** after a `phosh` restart, dead `/run/user/32011/pulse/{native,dbus-socket,pid}` files caused `/usr/lib/berlin-audio/start` (`[[ ! -e $XDG_RUNTIME_DIR/pulse/native ]]`) to loop for 60s and exit `1`. Added `droidian/dualboot/overlay/etc/systemd/system/berlin-audio-persist.service.d/10-berlin-clean-stale-pulse.conf` (`ExecStartPre` removes stale `native`, `dbus-socket`, and `pid` only when no `pulseaudio` process is running).
- **Verified:** All 9 Mutter scales (`1.0`, `1.25`, `1.5`, `1.739`, `2.0`, `2.264`, `2.5`, `2.727`, `3.0`) switched cleanly with live frame updates (`33-53` frames in `0.6s` per step, `[berlin-scale] armed frame timer` logged 27 times), then restored `Scale: 3.000000` (`300%`) at `144.000000 Hz`. `berlin-scale-fix.service`, `berlin-display-tune.service`, `berlin-audio-persist.service`, and `phosh.service` are `active`; `sink.primary_output` and `source.primary_input` are present; `mmsd-tng.service` is `inactive` (`NRestarts=0`); `phoc` threads stay on `4-7` with `GSK_RENDERER=gl`; EFS `sdd`, `sdd14`, `sde12`, `sde13`, `sde14`, `sde2` remained `ro=1 w=0 sec=0`.

### ADSP Moto Gestures (`berlin-moto-gestures`)
- **Daemon:** `droidian/dualboot/overlay/usr/local/libexec/berlin-moto-gestures.py` (user service: `etc/systemd/user/berlin-moto-gestures.service`, enabled via `graphical-session.target.wants/`).
- **Transport:** Non-root Python daemon subscribing directly to Qualcomm SSC (`AF_QIPCRTR`, QMI `SNS_CLIENT_SVC` = `400`) with automatic SUID resolution, on-change wakeup delivery, and reconnect backoff:
  - `mot_chopchop`: double haptic pulse via `berlin-haptics-ff` + toggles PM8350C rear torch (`led:torch_0`, `led:torch_1`, `led:switch_2`) via `systemd-logind`.
  - `mot_camgest`: double haptic pulse + wakes display if off + launches `droidian-camera` (cleans up hung `binder_thread_read` camera processes and turns off active torch first).
  - `mot_ltv`: Lift to View silently wakes the display when `bl_power != 0`.

### Screen-off fingerprint unlock (`berlin-fpd-unlockd`)
- **Root causes:**
  1. Stock `/usr/bin/fpd-unlockd` calls `org.droidian.fingerprint.Abort()` as soon as `IdleHint` becomes `true` (screen off) and does not start `Identify()` on lock.
  2. `/usr/bin/droidian-fpd` runs an internal 30-second single-shot `QTimer` connected to `slot_cancelIdentify()`, stopping detection unless re-armed.
  3. After 60s idle (`org.gnome.desktop.session idle-delay`), `phoc`'s `ext_idle_notifier_v1` fires `idled` and `gsd-power` enters blank mode. Waking solely via D-Bus `PowerSaveMode=0` + `UnlockSession` does **not** reset `ext_idle_notifier_v1`, causing `gsd-power` to immediately re-blank (`PowerSaveMode=3`) and re-lock the session (flickering loop).
- **Changes:**
  - `droidian/dualboot/overlay/usr/local/libexec/berlin-fpd-unlockd.py` and `droidian/dualboot/overlay/etc/systemd/user/fpd-unlockd.service.d/90-berlin-screenoff.conf` (`Environment=WAYLAND_DISPLAY=wayland-0`):
    - Tracks only `org.freedesktop.login1.Session.LockedHint` (ignores `IdleHint`) and reads `/sys/class/backlight/panel0-backlight/bl_power` as the single screen-power check.
    - Wakes the display and resets `ext_idle_notifier_v1` natively via Wayland `zwp_virtual_keyboard_v1` emitting `KEY_WAKEUP` (evdev `143` / `XF86WakeUp`), waits for `bl_power == 0` + `180 ms` settle, then calls `UnlockSession` (no `PowerSaveMode=1` toggling; `PowerSaveMode=0` is used only as a single 400 ms fallback if `KEY_WAKEUP` fails).
    - Tracks `KEY_POWER` on `berlin-hwkeys-uinput` (fallback `qpnp_pon`) for smart lock cooldowns (`650 ms` after release / `600 ms` min post-release / `300 ms` idle lock), plus an `800 ms` `MIN_OFF_BEFORE_WAKE_MS` guard after lock.
    - Re-arms `Identify()` in `60 ms` after `droidian-fpd`'s 30s timeout (fast `150 -> 300 -> 600 ms` retry on `rc=3`), refreshes `Identify()` on `PowerSaveMode` `0 -> non-0` while locked, backs off `30 s` on `ERROR_LOCKOUT`, and never interrupts `FPSTATE_ENROLLING`.
    - Logs diagnostics (including `AcquisitionInfo`) to `~/.cache/fpd-unlockd-screenoff.log` (capped at 256 KB).
- **Verified:** `py_compile` and `--self-test` passed (`17/17` scenarios); live `--test-wakeup` logged `Keycode 143 pressed. is_wakeup=1` in `/tmp/berlin-phoc.log`.

---

## 6. Швидкий чекліст перевірки після холодного старту

```sh
python3 work/berlin/dualboot/console-sync-fixed.py --reconnect --timeout 35 -c '
df -h / | tail -n 1
grep " / " /proc/mounts
for d in sdd sdd14 sde12 sde13 sde14 sde2; do
  ro=$(cat /sys/class/block/$d/ro)
  set -- $(cat /sys/class/block/$d/stat)
  echo "$d ro=$ro w=$5 sec=$7"
done
for p in /sys/devices/system/cpu/cpufreq/policy*; do
  echo "${p##*/}=$(cat $p/scaling_governor)"
done
find /sys/fs/cgroup -name cgroup.freeze -exec grep -H 1 {} + 2>/dev/null || echo "FROZEN=NONE"
for u in berlin-efs-guard berlin-persist-shadow lxc@android android-service@hwcomposer phosh berlin-wifi berlin-audio-early berlin-audio-persist berlin-netmgrd ModemManager geoclue berlin-camera berlin-cpu-governor berlin-bt-setup berlin-bt-persistent bluebinder bluetooth; do
  printf "%-25s %s\n" "$u" "$(systemctl is-active $u 2>&1 || true)"
done
'
```

## 7. Правила безпеки та комітів
- **Еталони недоторканні** (`v31`, `v32`, `dualboot/rootfs.img`, `dualboot/berlin-dualboot*.img`).
- **EFS / Modem — лише Read-Only** (`sdd`, `sdd14`, `sde12`, `sde13`, `sde14`, `sde2`: `ro=1 w=0 sec=0`).
- **Перед будь-яким ребутом:** завжди виконувати `sync`.
- **Публічні коміти в `TaZ1kS/droidian-adaptation-berlin`:** лише чисті скрипти, юніти та документація — без серійних номерів, IMSI, IMEI, номерів телефонів, Wi-Fi SSID, паролів, токенів, сирих GPS-координат і приватних IP.
