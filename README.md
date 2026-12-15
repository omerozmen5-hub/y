# ytauto: tam otomatik "yüzsüz" YouTube kanalı

ytauto, GitHub Actions üzerinde zamanlanmış olarak çalışır ve her çalıştırmada insan
müdahalesi olmadan bir İngilizce YouTube videosu üretip yükler:

1. Claude (Claude Opus 5.5) kanalın konusu içinde **daha önce işlenmemiş** bir konu seçer
   ve senaryoyu yazar: başlık, açıklama, etiketler, sahneler, küçük resim metni.
2. Metin **edge-tts** ile ücretsiz bir Microsoft sinir ağı sesiyle seslendirilir; kelime
   zamanlamaları da alınır.
3. Her sahne için **Pixabay**'den telifsiz stok video veya fotoğraf indirilir (ücretsiz
   anahtar). Elinizde eski bir **Pexels** anahtarı varsa Pexels de ikinci kaynak olarak
   kullanılır. Görüntü bulunamazsa animasyonlu bir gradyan arka plan üretilir, yani
   görüntü bulunamadığı için çalıştırma asla başarısız olmaz.
4. Kelime kelime vurgulanan altyazılar videoya gömülür ve **ffmpeg** ile video oluşturulur:
   - uzun video: 1920x1080;
   - Shorts: 1080x1920, en fazla 58 saniye.

   `assets/music` klasöründe müzik varsa fon müziği de eklenir.
5. Uzun videolar için bir küçük resim (thumbnail) oluşturulur.
6. Video **YouTube Data API v3** ile yüklenir. Yapay zekâ beyanı (`containsSyntheticMedia`)
   ve açıklamadaki stok görüntü kaynak gösterimi otomatik eklenir, örneğin
   "Video by ... on Pixabay: <sayfa adresi>".
7. Yayınlanan konu `data/history.json` dosyasına yazılır ve workflow tarafından depoya
   commit edilir. Böylece aynı konu tekrar seçilmez.

Varsayılan zamanlama günde 4 videodur: 2 Shorts ve 2 uzun video (saatler UTC'dir).

| UTC   | Türkiye (UTC+3) | Format |
|-------|-----------------|--------|
| 06:07 | 09:07           | short  |
| 11:07 | 14:07           | long   |
| 15:07 | 18:07           | short  |
| 19:07 | 22:07           | long   |

## Mimari

```
GitHub Actions (cron, UTC)            workflow_dispatch (elle: format, dry_run)
            \                                  /
             v                                v
   python -m ytauto run --format auto|long|short [--dry-run]       (src/ytauto/cli.py)
             |  config.yaml okunur; "auto" -> schedule'daki en yakın saat -> long/short
             v
   pipeline.run(fmt, cfg, dry_run)                                  (src/ytauto/pipeline.py)
     0. YouTube kimlik bilgileri ön kontrolü (gerçek yüklemede; Claude'a para harcamadan önce)
     1. history.py    data/history.json -> son 60 konu ("bunları tekrar etme")
     2. llm.py        Claude Opus 5.5 (adaptive thinking, JSON şema) -> VideoScript
     3. tts.py        edge-tts -> sahne başına mp3 + kelime zamanlamaları
                      Shorts 58 sn'yi aşarsa: hız +10% -> +20% -> Claude'dan daha kısa metin
     4. media.py      Pixabay video -> Pexels video -> Pixabay foto -> Pexels foto
                      -> üretilmiş gradyan (+ kaynak gösterimi); yalnızca anahtarı olan
                      siteler kullanılır, arama sonuçları 24 saat önbellekte tutulur
     5. subtitles.py  kelime vurgulu .ass altyazı
     6. render.py     ffmpeg: klipler + ses + altyazı + fon müziği -> video.mp4
     7. thumbnail.py  Pillow -> thumbnail.jpg (yalnızca uzun video)
     8. uploader.py   YouTube Data API v3 (kesintiye dayanıklı yükleme) + küçük resim
     9. history.py    SADECE başarılı yüklemeden sonra kaydedilir (dry run asla yazmaz)
             |
             +--> output/<run_id>/        -> workflow artifact (küçük dosyalar 7 gün, video 1 gün)
             +--> data/history.json       -> depoya commit (dalın en güncel hâline eklenir)
             +--> .cache/stock/           -> actions/cache (stok arama önbelleği, çalıştırmalar arasında)
```

Her çalıştırma `output/<UTC zaman damgası>-<format>/` klasörüne yazılır, örneğin
`output/20261214-110712-long/`. Video oluşturulduktan sonra büyük ara dosyalar (indirilen
görüntüler, sahne sesleri) silinir. Klasörde şunlar kalır:

| Dosya            | İçerik                                                        |
|------------------|---------------------------------------------------------------|
| `video.mp4`      | Hazır video                                                   |
| `thumbnail.jpg`  | Küçük resim (yalnızca uzun video)                             |
| `script.json`    | Claude'un yazdığı senaryo                                     |
| `captions.ass`   | Altyazı dosyası                                               |
| `metadata.json`  | YouTube'a gönderilen başlık, açıklama, etiketler ve durum     |
| `result.json`    | Çalıştırmanın sonucu (`RunResult`): video kimliği, URL, süre  |
| `run.log`        | Bu çalıştırmanın günlüğü                                      |

`video.mp4` yalnızca dry run'larda ve başarısız çalıştırmalarda, ayrı bir
`ytauto-<run_id>-<deneme>-video` artifact'ı olarak yüklenir ve 1 gün saklanır. Başarılı
yüklemelerde video zaten YouTube'dadır; artifact'ta sadece küçük dosyalar (7 gün) tutulur.

## Kurulum: tek tıkla kurulum sihirbazı (önerilen yol)

Kurulumun tamamını bir sihirbaz yapar. Siz yalnızca tarayıcıda giriş yapar, birkaç düğmeye
basar ve anahtarları kopyalayıp yapıştırırsınız. Toplam süre yaklaşık 30-45 dakikadır
(Google Cloud adımları 5-10 dakika, deneme videosu 5-10 dakika).

### Gerekenler

- İnternete bağlı, tarayıcısı olan bir bilgisayar: Windows 10/11, macOS veya Linux.
- Bir **GitHub** hesabı. Yoksa sihirbazın açtığı giriş sayfasından ücretsiz açabilirsiniz.
- Bir **Google hesabı** ve bu hesaba ait bir **YouTube kanalı**. Kanalınız yoksa önce
  <https://www.youtube.com/create_channel> adresinden açın.
- Bir **Anthropic (Claude Console)** hesabı ve birkaç dolar kredi (ör. 5-10 $). Hesabı
  sihirbaz sırasında da açabilirsiniz. API kullanımı claude.ai aboneliğinden ayrı faturalanır.
- Ücretsiz bir **Pixabay** hesabı (sihirbaz sırasında açılır).
- **Python 3.10+**, **Git** ve **GitHub CLI (gh) 2.36+**. Bunları kurmanıza genellikle gerek yoktur:
  - Windows: `KURULUM.bat` eksik olanları bulur ve izninizle `winget` ile kurar.
  - macOS: Homebrew kuruluysa `KURULUM.command` eksikleri onunla kurmayı teklif eder;
    Homebrew yoksa ne yapacağınızı ekranda anlatır.
  - Linux: `kurulum.sh` eksikleri kurmak için gereken komutları gösterir.

### 1. Sihirbazı başlatın

1. Proje klasörünü bilgisayarınıza alın. ZIP olarak indirdiyseniz **önce çıkarın**:
   Windows'ta ZIP dosyasına sağ tıklayıp **Tümünü ayıkla** (Extract All) deyin, macOS'ta ZIP
   dosyasına çift tıklayın. Dosyaları ZIP'in içinden çalıştırmayın.
2. Çıkardığınız klasörde, işletim sisteminize göre:
   - **Windows:** `KURULUM.bat` dosyasına çift tıklayın.
     - Windows bir güvenlik uyarısı gösterirse: "Windows bilgisayarınızı korudu" ekranında
       **Ek bilgi** (More info) ve sonra **Yine de çalıştır** (Run anyway) deyin; "Yayımcı
       doğrulanamadı" penceresinde **Çalıştır** (Run) deyin.
     - Python, Git veya GitHub CLI eksikse sihirbaz sorar: `E` yazın, Windows'un izin
       sorularına **Evet** deyin. Kurulum bitince **pencereyi kapatın ve `KURULUM.bat`
       dosyasına tekrar çift tıklayın** (yeni programlar ancak yeni pencerede bulunur).
       Yine bulunamazsa bilgisayarı yeniden başlatıp tekrar deneyin.
   - **macOS:** `KURULUM.command` dosyasına çift tıklayın; Terminal'de açılır.
     - macOS "açılamıyor" / "Apple doğrulayamadı" derse: dosyaya sağ tıklayıp (veya
       Control tuşuna basılıyken tıklayıp) **Aç** (Open) deyin, çıkan pencerede yine **Aç**
       deyin.
     - macOS 15 (Sequoia) ve sonrasında bu yol çalışmayabilir. O zaman bir kez çift
       tıklayıp uyarıyı kapatın, **Sistem Ayarları > Gizlilik ve Güvenlik** (System
       Settings > Privacy & Security) bölümünün altındaki **Yine de Aç** (Open Anyway)
       düğmesine basın ve onaylayın.
     - Her durumda çalışan yol: Terminal'i açın (Cmd+Boşluk, "Terminal" yazın), `bash `
       yazın (sonunda bir boşlukla), `kurulum.sh` dosyasını Terminal penceresine sürükleyip
       bırakın ve Enter'a basın.
   - **Linux:** Klasörde bir terminal açıp `bash kurulum.sh` çalıştırın. Eksik program varsa
     kurulum komutlarını gösterir (Debian/Ubuntu, Fedora); kurduktan sonra tekrar çalıştırın.
3. Sihirbaz önce proje klasöründe kendine ait bir Python ortamı (`.venv`) kurar ve gerekli
   paketleri yükler (1-3 dakika). Sonra 7 adımı sırayla yürütür.

İstediğiniz an **Ctrl+C** ile çıkabilirsiniz. Sihirbazı tekrar çalıştırdığınızda tamamlanan
adımlar atlanır.

### 2. Sihirbazın sizden isteyecekleri

Gizli anahtarları yapıştırdığınızda **ekranda hiçbir şey görünmez**; bu bir güvenlik
önlemidir. Yapıştırıp Enter'a basın, sihirbaz kaç karakter aldığını yazar. Sorulardaki
büyük harf, yalnızca Enter'a basınca seçilecek cevaptır: `(E/h)` = Enter evet demektir,
`(e/H)` = Enter hayır demektir.

1. **Gerekli programlar:** sizden bir şey istenmez; Python, Git ve GitHub CLI kontrol edilir.
2. **GitHub girişi:**
   - Enter'a basın. "Authenticate Git with your GitHub credentials?" sorulursa Enter (Yes).
   - Ekranda 8 karakterlik bir kod çıkar ("one-time code", ör. `ABCD-1234`). "Press Enter to
     open ... in your browser" yazınca Enter'a basın; açılan sayfada giriş yapın (hesabınız
     yoksa açın), kodu girin ve **Authorize github** deyin.
   - Gösterilen GitHub hesabını onaylayın. Sihirbaz isterse aynı işlemi bir kez daha,
     `workflow` izni için yapın.
3. **GitHub deposu (repo):**
   - Repo adı: Enter'a basarsanız `youtube-otomasyon` olur, isterseniz başka bir ad yazın.
   - Public mi, private mi: Enter = **public** (önerilen). Seçimin anlamı için aşağıdaki
     "Public mi, private mi?" bölümüne bakın.
   - Bu adda dolu ve bu projeyle ilgisi olmayan bir repo zaten varsa sihirbaz ona dokunmaz.
     Yalnızca repo adını aynen yazarak onaylarsanız içeriğini bu projeyle değiştirir
     (eski hâli repo geçmişinde kalır, zorla üzerine yazma yapılmaz).
4. **Claude (Anthropic) API anahtarı** (`ANTHROPIC_API_KEY`, zorunlu):
   - Sihirbaz <https://platform.claude.com/keys/api-keys> sayfasını açar. Giriş yapın veya
     hesap açın.
   - Sol menüdeki **Billing** bölümünden kredi yükleyin.
   - **Create Key** deyin, anahtarı (`sk-ant-...`) kopyalayıp sihirbaza yapıştırın.
   - Sihirbaz anahtarı çok küçük bir istekle dener (maliyeti bir sentin çok altındadır).
     Kredi yoksa veya anahtar yanlışsa ne yapmanız gerektiğini yazar.
5. **Stok görüntüler: Pixabay** (`PIXABAY_API_KEY`, ücretsiz, şiddetle önerilir):
   - Açılan sayfada ücretsiz hesap açın ve e-postanıza gelen onay bağlantısına tıklayın
     (hesabınız varsa yalnızca giriş yapın), sonra Enter'a basın.
   - Açılan API sayfasında aşağı inin: **Parameters** tablosunun **key (required)**
     satırında size özel anahtarınız yazar. Yalnızca o değeri kopyalayıp yapıştırın.
     Görmüyorsanız sayfanın üstünden giriş yapıp sayfayı yenileyin.
   - Sihirbaz anahtarı küçük bir aramayla dener. Bu adımı atlamak mümkündür ama önerilmez:
     anahtar olmadan videolarda yalnızca renkli arka planlar olur.
   - Ardından **Pexels** sorulur: "Elinizde eski bir Pexels API anahtarı var mı?" Pexels,
     30 Eylül 2026'dan beri yeni API anahtarı vermiyor. Daha önce aldığınız bir anahtarınız
     yoksa yalnızca **Enter** (hayır) deyin; Pixabay yeterlidir.
6. **YouTube izni:** Google'ın kuralı gereği bu kısım sizin hesabınızla tarayıcıda yapılır.
   Sihirbaz her adımın sayfasını açar ve ne yapacağınızı yazar. YouTube kanalınız hangi
   Google hesabındaysa o hesapla giriş yapın. Sayfalar İngilizce olabilir.
   - Bilgisayarınızda daha önce indirilmiş bir Google istemci dosyası (`client_secret*.json`)
     varsa sihirbaz onu kullanmak isteyip istemediğinizi sorar. Bu kurulum için aşağıdaki
     adımları yapıp siz indirmediyseniz Enter (hayır) deyin.
   - **A) Proje:** "Project name" kutusuna `ytauto` yazıp **Create** deyin. 10-20 saniye
     sonra sayfanın en üstündeki proje seçicide `ytauto` seçili olsun. Sonraki bütün adımlar
     bu projede yapılmalı.
   - **B) API:** **YouTube Data API v3** sayfasında **Enable** deyin ("Manage" yazıyorsa
     zaten açıktır).
   - **C) İzin ekranı (Google Auth Platform):** **Get started** > App name: `ytauto`, User
     support email: e-postanız > Next > Audience: **External** > Next > Contact information:
     e-postanız > Next > "I agree..." kutusunu işaretleyin > Continue > **Create**.
   - **D) Yayınlama (ÇOK ÖNEMLİ):** Audience sayfasında "Publishing status" altında
     **Publish app** > **Confirm**. Durum **In production** olmalı.
     - Neden: "Testing" durumundaki uygulamaların YouTube izni **7 gün sonra** geçersiz
       olur ve yüklemeler durur. Testing'deyken alınan izin, yayınladıktan sonra da 7 günde
       biter; bu yüzden önce yayınlanır, sonra izin alınır.
     - Google doğrulaması gerekmez (uygulamayı yalnızca siz kullanıyorsunuz);
       "verification" uyarılarını geçebilirsiniz.
     - **Publish app** düğmesi gri ise: sihirbazın gösterdiği **Branding** sayfasında App
       name, User support email ve en alttaki Developer contact information alanlarını
       doldurup **Save** deyin, sonra geri dönüp **Publish app** deyin.
   - **E) İstemci (client):** Application type: **Desktop app** > Name: `ytauto` > **Create**.
     Açılan pencerede **Download JSON** deyin. Google bu dosyayı yalnızca bu pencerede verir;
     pencereyi kapattıysanız yeni bir istemci oluşturun. Sihirbaz dosyayı İndirilenler
     (Downloads) klasöründe kendisi bulur; bulamazsa dosyayı sihirbaz penceresine
     sürükleyip bırakmanızı ister. macOS "Terminal, İndirilenler klasöründeki dosyalara
     erişmek istiyor" diye sorarsa **İzin Ver** (Allow) deyin.
   - **İzin:** Enter'a basınca tarayıcıda Google'ın izin sayfası açılır. Kanalın bağlı olduğu
     hesabı seçin (marka hesabı kullanıyorsanız doğru kanalı seçin). "Google bu uygulamayı
     doğrulamadı" uyarısı normaldir (uygulama sizin): **Gelişmiş** (Advanced) >
     **ytauto (güvenli değil) sayfasına git** (Go to ytauto (unsafe)) > izin ekranında
     **Tümünü seç** ile bütün kutuları işaretleyip **Devam** (Continue) deyin.
   - **Kanal:** Sihirbaz bulunan kanalın adını ve adresini gösterir. Doğru kanalsa onaylayın;
     değilse "h" deyip tekrar deneyin ve tarayıcıda doğru hesabı/kanalı seçin.
7. **Kanal konusu ve deneme videosu:**
   - Mevcut kanal konusu (niş) gösterilir. Değiştirmek isterseniz İngilizce yazın (ör.
     `ancient history mysteries`), aynı kalsın diye yalnızca Enter'a basın.
   - "Deneme videosu üretilsin mi?" sorusuna Enter (evet) deyin. GitHub'da bir deneme
     Shorts videosu üretilir ama **YouTube'a yüklenmez**. 5-10 dakika sürer (Claude ücreti
     yaklaşık 0,1-0,2 $). Bitince video `output/deneme-<çalıştırma no>/` klasörüne iner ve
     açılır. Bu sırada pencereyi kapatmayın.

### 3. Sihirbazın kendisinin yaptıkları

- Proje için ayrı bir Python ortamı (`.venv`) kurar; bilgisayarınızdaki diğer Python
  kurulumlarına dokunmaz.
- Proje klasörünü bir git deposu yapar, GitHub'da repoyu oluşturur ve kodu yükler. Asla
  zorla yükleme (force push) yapmaz; GitHub'daki yeni kayıtları (ör. botun video geçmişi)
  önce alır.
- Her anahtarı kaydetmeden önce gerçekten çalıştığını test eder.
- Bütün anahtarları GitHub Secrets'a şifreli kaydeder (secret adları aşağıdaki tablodaki
  gibidir). Anahtarlar diske yazılmaz, ekrana basılmaz ve komut satırında görünmez.
- YouTube iznini alır ve videoların yükleneceği kanalı gösterir (YouTube kotasından 1 birim).
- Kanal konusunu değiştirdiyseniz `config.yaml` dosyasındaki `channel.niche` satırını
  günceller ve GitHub'a yükler.
- Deneme çalıştırmasını başlatır, bitene kadar izler, videoyu indirip açar. Deneme başarısız
  olursa çalıştırmanın adresini ve hata veren adımların adlarını yazar.
- Sonunda bir özet gösterir: repo ve Actions adresleri, video saatleri (Türkiye saati ve
  UTC) ve aşağıdaki önemli uyarılar.

### 4. Kurulumdan sonra

- Videolar bundan sonra zamanlama saatlerinde **kendiliğinden** üretilir ve yüklenir; ilk
  gerçek yükleme bir sonraki zamanlama saatinde olur. Durdurmak için: GitHub'da
  **Actions > YouTube video > "..." > Disable workflow**; yeniden başlatmak için
  **Enable workflow**.
- Google, denetimden geçmemiş yeni API projelerinin yüklediği videoları **gizli (private)
  olarak kilitler** ve bu kilit YouTube Studio'dan kaldırılamaz (Kritik uyarı 1). Kilidi
  kaldırmak için denetim (audit) başvurusu yapın; denetim haftalar sürebilir ve Google
  başvuruyu reddedebilir. **Bu sürede de her video Claude kredisi harcar** (varsayılan
  zamanlamayla ayda yaklaşık $25-40) ama videoları kimse göremez. Bunu istemezseniz
  otomasyonu yukarıdaki gibi durdurun (**Disable workflow**). Diğer seçenekler Kritik
  uyarı 1'de.
- Özel küçük resimler ve 15 dakikadan uzun videolar için kanalınızı telefonla doğrulayın:
  <https://www.youtube.com/verify>.
- Ayarları (`config.yaml`) değiştirmenin en kolay yolu: GitHub'da repodaki `config.yaml`
  dosyasını açın, kalem simgesiyle düzenleyin ve **Commit changes** deyin. Bilgisayarınızdaki
  `config.yaml` dosyasını değiştirip sihirbazı tekrar çalıştırırsanız sihirbaz da
  değişikliği GitHub'a yükler. Aynı dosyayı hem GitHub'da hem bilgisayarınızda
  değiştirmeyin: ikisi çakışırsa sihirbaz GitHub'daki hâli kullanmayı önerir (bkz. Sorun
  giderme).
- Kurulum sırasında, secret'lar henüz eklenmeden bir zamanlama saati gelirse GitHub'da
  kırmızı (başarısız) bir çalıştırma görebilirsiniz. Bu zararsızdır: çalıştırma YouTube
  kimlik bilgileri ön kontrolünde, Claude'a para harcanmadan durur.

### Sihirbazı tekrar çalıştırmak

Sihirbazı istediğiniz kadar tekrar çalıştırabilirsiniz (aynı `KURULUM.bat` /
`KURULUM.command` / `bash kurulum.sh`). Kayıtlı anahtarlar için "Değiştirmek ister
misiniz?" diye sorar; Enter (hayır) derseniz olduğu gibi kalır. Şunlar için kullanın:

- **YouTube iznini yenilemek** (ör. yüklemeler `invalid_grant` hatası veriyorsa veya
  kanalı değiştirmek istiyorsanız): "YouTube izni zaten kayıtlı. Yenilemek ister misiniz?"
  sorusuna `e` deyin. Önce Google Cloud'da uygulamanın **In production** durumunda
  olduğundan emin olun (D adımı). Daha önce indirdiğiniz JSON dosyası hâlâ duruyorsa
  sihirbaz onu kullanmayı önerir; silindiyse Google Cloud adımları tekrar gösterilir:
  A-D zaten yapıldıysa Enter'a basarak geçin ve E adımında yeni bir Desktop app istemcisi
  oluşturun.
- **Bir anahtarı değiştirmek** (ör. yeni bir Anthropic veya Pixabay anahtarı): ilgili soruya
  `e` deyin.
- **Kanal konusunu değiştirmek** ve bilgisayarınızda yaptığınız değişiklikleri GitHub'a
  yüklemek.

## Elle kurulum (ileri seviye)

Sihirbazın yaptığı her şeyi elle de yapabilirsiniz. Bu bölüm, sihirbazı kullanamayanlar
veya adımları kendisi yapmak isteyenler içindir.

Gerekenler: bir GitHub hesabı; bir Google hesabı ve bu hesaba ait YouTube kanalı; kredi
yüklenmiş bir Anthropic (Claude Console) hesabı; yerelde Python 3.11+ (yalnızca d)
adımındaki token'ı almak ve isteğe bağlı yerel testler için).

### a) Anthropic API anahtarı (`ANTHROPIC_API_KEY`)

1. <https://platform.claude.com> adresinde (Claude Console) oturum açın veya hesap oluşturun.
2. **Billing** bölümünden kredi yükleyin. API kullanımı claude.ai aboneliğinden ayrı faturalanır.
3. **API Keys** bölümünde (<https://platform.claude.com/keys/api-keys>) yeni bir anahtar
   oluşturun. Bu anahtar GitHub secret'ı `ANTHROPIC_API_KEY` olacak.

> Yalnızca **yerel** denemeler için: anahtar oluşturmak yerine [`ant` CLI](https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart)
> ile tarayıcıdan bir kez `ant auth login` yapabilirsiniz. Anthropic SDK bu oturumu otomatik
> bulur. GitHub Actions'ta bu oturum **kullanılamaz**, orada API anahtarı gerekir.
> Claude Code kullanıyorsanız ve Claude Code kendi `/login` oturumunun bitmek üzere olduğunu
> veya bittiğini söylüyorsa, önce `/login` yapın. Aksi hâlde Claude Code sormadan bu
> oturuma geçebilir ve kullanım Console organizasyonunuza faturalanır.

### b) Pixabay API anahtarı (`PIXABAY_API_KEY`, ücretsiz, önerilir)

1. <https://pixabay.com/accounts/register/> adresinde ücretsiz hesap açın ve e-postanızı
   onaylayın.
2. Giriş yapmışken <https://pixabay.com/api/docs/> sayfasını açın. **Parameters**
   tablosunun **key (required)** satırında anahtarınız yazar. Bu değer GitHub secret'ı
   `PIXABAY_API_KEY` olacak.
3. Limit 60 saniyede 100 istektir. ytauto sınıra gelince bekler; günde 4 video için
   fazlasıyla yeterlidir.
4. Pixabay API kuralları arama sonuçlarının 24 saat önbellekte tutulmasını ve dosyaların
   indirilmesini (doğrudan bağlantı verilmemesini) ister. ytauto ikisini de otomatik yapar:
   arama sonuçları `.cache/stock/` klasöründe tutulur ve workflow bu klasörü
   `actions/cache` ile çalıştırmalar arasında saklar.
5. Anahtar yoksa veya geçersizse ve başka bir stok kaynağı da yoksa videolar üretilmiş
   gradyan arka planlarla yapılır. Bu durum çalıştırmayı durdurmaz ama video daha sade
   görünür.

Kaynak gösterimi ("Video by ... on Pixabay: <sayfa adresi>") açıklamaya otomatik eklenir.

### c) Pexels API anahtarı (`PEXELS_API_KEY`, isteğe bağlı)

Pexels, 30 Eylül 2026'dan beri **yeni API anahtarı vermiyor**. Daha önce aldığınız bir
anahtar çalışmaya devam eder; varsa `PEXELS_API_KEY` secret'ı olarak ekleyin. ytauto önce
Pixabay'i, sonra Pexels'i dener (sıra `config.yaml` içindeki `media.providers` ile
değiştirilebilir). Anahtarınız yoksa bu adımı atlayın.

### d) Google Cloud ve YouTube yetkilendirmesi

`YT_CLIENT_ID`, `YT_CLIENT_SECRET` ve `YT_REFRESH_TOKEN` değerleri bu adımda üretilir.

1. <https://console.cloud.google.com> adresinde yeni bir proje oluşturun ve sayfanın
   üstündeki proje seçicide bu projeyi seçin.
2. **APIs & Services > Library** bölümünde **YouTube Data API v3**'ü bulup **Enable** deyin.
3. **OAuth consent screen** ekranını yapılandırın. Yeni arayüzde bu ekranın adı
   **Google Auth Platform**'dur ve **Branding / Audience / Clients** gibi bölümlerden oluşur.
   - **Get started** ile başlayın; uygulama adı ve e-posta alanlarını doldurun.
   - User type / Audience: **External**.
4. **ÖNEMLİ:** Uygulamayı yayınlayın: **Audience** bölümünde **Publish app**, yani
   **In production** durumuna alın.
   - "Testing" durumundaki uygulamaların refresh token'ı **7 gün sonra geçersiz olur** ve
     yüklemeler `invalid_grant` hatasıyla durur.
   - Testing durumundayken alınmış bir token yayınladıktan sonra da 7 günlük kalır. Önce
     yayınlayın, sonra token'ı alın.
   - Uygulamayı yalnızca kendiniz kullandığınız için Google doğrulamasına gerek yoktur.
     Giriş sırasında "Google bu uygulamayı doğrulamadı" uyarısı çıkarsa
     **Advanced > Go to ... (unsafe)** ile devam edin.
5. **Clients** bölümüne gidin (eski arayüzde **Credentials > Create credentials > OAuth
   client ID**) ve yeni bir istemci oluşturun.
   - Uygulama türü: **Desktop app**.
   - JSON dosyasını indirin ve proje klasörüne `client_secret.json` adıyla kaydedin.
     `.gitignore` bu dosyayı zaten dışarıda bırakır; **asla commit etmeyin**.
6. Token'ı **kendi bilgisayarınızda**, tarayıcısı olan bir makinede alın:

   ```bash
   pip install google-auth-oauthlib
   python scripts/get_refresh_token.py client_secret.json
   ```

   Açılan sayfada kanalın sahibi olan hesapla giriş yapın. Marka hesabı kullanıyorsanız
   doğru kanalı seçin ve **tüm izinleri** onaylayın.
7. Betik `YT_CLIENT_ID`, `YT_CLIENT_SECRET` ve `YT_REFRESH_TOKEN` değerlerini yazdırır.
   Bunları bir sonraki adımda secret olarak ekleyin.

### e) GitHub deposu ve secret'lar

1. GitHub'da yeni bir depo oluşturun. Public mi, private mi olacağına aşağıdaki bölüme göre
   karar verin.
2. Kodu gönderin:

   ```bash
   git init -b main
   git add .
   git commit -m "ytauto"
   git remote add origin https://github.com/<kullanici>/<depo>.git
   git push -u origin main
   ```

3. **Settings > Secrets and variables > Actions > New repository secret** ile şu secret'ları
   ekleyin. Adlar birebir aynı olmalı:

   | Secret              | Gerekli mi?                                    | Kaynak     |
   |---------------------|------------------------------------------------|------------|
   | `ANTHROPIC_API_KEY` | Evet                                           | a) adımı   |
   | `PIXABAY_API_KEY`   | Önerilir (yoksa gradyan arka plan)             | b) adımı   |
   | `PEXELS_API_KEY`    | İsteğe bağlı (yalnızca eski bir anahtarınız varsa) | c) adımı |
   | `YT_CLIENT_ID`      | Evet                                           | d) adımı   |
   | `YT_CLIENT_SECRET`  | Evet                                           | d) adımı   |
   | `YT_REFRESH_TOKEN`  | Evet                                           | d) adımı   |

   GitHub CLI ile de eklenebilir: `gh secret set ANTHROPIC_API_KEY` komutu değeri sorar,
   böylece değer kabuk geçmişine düşmez.

Ek notlar:

- Workflow, `data/history.json` dosyasını depoya geri yazmak için `contents: write` izni
  ister. Push 403 hatası verirse
  **Settings > Actions > General > Workflow permissions** ayarını
  **Read and write permissions** yapın.
- Workflow dosyası varsayılan dala (`main`) ulaştığı anda zamanlanmış çalıştırmalar
  devreye girer. Secret'lar eklenmeden başlayan bir çalıştırma, YouTube kimlik bilgileri
  ön kontrolünde **Claude'a para harcanmadan** hatayla durur. Bu zararsızdır.

#### Public mi, private mi?

Sihirbaz **public** önerir; elle kurulumda da aynı kıyaslama geçerlidir.

- **Public:** standart GitHub runner'larında GitHub Actions ücretsizdir; dakika sınırı
  sorun olmaz. Secret'lar (anahtarlar) public depoda da gizli kalır. Ama kod, `config.yaml`
  (kanal konusu), `data/history.json` (video başlıkları), çalıştırma günlükleri ve
  artifact'lar (deneme videoları dahil) herkese açıktır.
- **Private:** her şey yalnızca size görünür, ama planınızın aylık kotası kullanılır
  (GitHub Free: yaklaşık 2.000 dakika ve 500 MB artifact alanı). Varsayılan günde 4 video
  bu sınıra yaklaşır; ayrıntılar için "Maliyet" bölümüne bakın.

### f) İlk çalıştırma: önce dry run, sonra etkinleştirme

1. **Actions** sekmesine gidin. Actions kapalıysa **Settings > Actions > General** bölümünden
   açın.
2. **YouTube video > Run workflow** seçin ve şu değerlerle başlatın:
   - `format`: `short` (en hızlısı);
   - `dry_run`: **işaretli**.
3. Çalıştırma bitince sayfanın altındaki artifact'ları indirin:
   - `ytauto-<run_id>-<deneme>`: `run.log`, senaryo, altyazılar, `metadata.json` ve küçük
     resim (7 gün saklanır);
   - `ytauto-<run_id>-<deneme>-video`: videonun kendisi. Yalnızca dry run'larda ve hata
     veren çalıştırmalarda yüklenir ve depolama kotasını doldurmaması için **yalnızca 1 gün**
     saklanır; o gün içinde indirin.

   Bu adımda video **yüklenmez** ve geçmiş dosyası değişmez.
   Videoyu, altyazıları ve `metadata.json` dosyasını inceleyin.
4. Aynı denemeyi `format: long` ile tekrarlayın.
5. Gerçek yüklemeyi test etmek için isterseniz `config.yaml` içinde
   `privacy_status: "private"` yapın, değişikliği commit edip push edin ve `dry_run`
   **işaretsiz** bir çalıştırma başlatın.
   Video YouTube Studio'da gizli olarak görünmeli ve `data/history.json` commit edilmeli.
6. Her şey doğruysa zamanlama zaten etkindir: varsayılan dalda olan workflow cron
   saatlerinde kendiliğinden çalışır.
   - Durdurmak için: **Actions > YouTube video > "..." > Disable workflow**.
   - Yeniden başlatmak için: **Enable workflow**.

Çalıştırma sonuçları her çalıştırmanın **Summary** sayfasında tablo olarak görünür:
çalıştırma kimliği, format, başlık, konu, süre ve URL.

### Yerelde çalıştırma (isteğe bağlı)

Python 3.11+ gerekir. Komutlar Linux/macOS kabuğu içindir.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt              # veya: pip install -e ".[dev]"
sudo apt-get install ffmpeg fonts-dejavu-core     # macOS: brew install ffmpeg (libass destekli olmalı)

export ANTHROPIC_API_KEY=...    # veya yalnızca yerelde: ant auth login
export PIXABAY_API_KEY=...      # önerilir (yoksa gradyan arka plan)
export PEXELS_API_KEY=...       # isteğe bağlı, yalnızca eski bir anahtarınız varsa
# Gerçek yükleme / YouTube kontrolü için ayrıca: YT_CLIENT_ID, YT_CLIENT_SECRET, YT_REFRESH_TOKEN

PYTHONPATH=src python -m ytauto check                     # kurulumu doğrula (1 kota birimi)
PYTHONPATH=src python -m ytauto check --skip-youtube      # YouTube API'sini çağırmadan
PYTHONPATH=src python -m ytauto run --format short --dry-run
PYTHONPATH=src python -m ytauto -v run --format auto      # -v: ayrıntılı günlük
PYTHONPATH=src python -m pytest -q                        # testler (tamamen çevrimdışı)
```

`pip install -e .` ile kurduysanız `PYTHONPATH=src python -m ytauto` yerine `ytauto`
yazabilirsiniz.

Komutların davranışı:

- `run`
  - Sonucu (`RunResult`) JSON olarak stdout'a yazar; günlükler stderr'e gider.
  - `--format auto`, `config.yaml` içindeki `schedule` tablosundan şu anki UTC saate en yakın
    dilimi seçer ve seçimini ekrana yazar.
- `check`, kurulumu tek tek kontrol eder ve her satırı `[OK]`, `[WARN]`, `[FAIL]` veya
  `[SKIP]` olarak işaretler. Kontrol edilenler:
  - yapılandırma dosyası ve zamanlama;
  - Claude kimlik bilgisi;
  - stok görüntü anahtarları: Pixabay ve Pexels için birer satır (anahtar varsa `[OK]`,
    yoksa nereden alınacağını söyleyen `[SKIP]`), ardından çalıştırmaların hangi siteleri
    hangi sırayla kullanacağı (hiç anahtar yoksa `[WARN]`);
  - YouTube secret'ları;
  - ffmpeg ve libass;
  - yazı tipi ve müzik klasörü;
  - YouTube kimlik doğrulaması (`channels.list` ile).
- Çıkış kodları:
  - `0` başarılı;
  - `1` çalıştırma veya kontrol başarısız;
  - `2` geçersiz yapılandırma veya komut kullanımı;
  - `130` kullanıcı tarafından kesildi.
- `config.yaml` içindeki göreli yollar (`history_path`, `output_dir`, `render.music_dir`,
  `render.font_file`, `media.cache_dir`) bu dosyanın bulunduğu klasöre göre çözülür.

## KRİTİK UYARILAR

### 1. Doğrulanmamış API projelerinin videoları "private" kilitlenir

28 Temmuz 2020'den sonra oluşturulmuş ve **denetimden geçmemiş** Google Cloud projeleri
üzerinden `videos.insert` ile yüklenen tüm videolar, `privacy_status` ayarınızdan bağımsız
olarak **private (gizli) olarak kilitlenir**. Sihirbazla oluşturduğunuz Google Cloud projesi
de buna dahildir. Bu durumda ytauto günlüğe bir uyarı yazar.

Bu kilit, sizin seçtiğiniz "gizli" ayarından farklıdır: kilitli bir videonun görünürlüğü
YouTube Studio'dan **değiştirilemez** ve kilide itiraz edilemez.

**Kilitli videolar da para harcatır.** Zamanlama çalışmaya devam eder ve her video yine
üretilir: Claude kredisi harcanır (varsayılan günde 4 videoda ayda yaklaşık **$25-40**,
bkz. Kritik uyarı 5), depo private ise GitHub Actions dakikaları da harcanır. Ama
videoları kimse göremez. Denetim sonuçlanana kadar şunlardan birini yapın:

- **Otomasyonu durdurun:** GitHub'da **Actions > YouTube video > "..." > Disable workflow**.
  Denetim onaylanınca **Enable workflow** ile yeniden başlatın.
- **Zamanlamayı azaltın:** `config.yaml` içindeki `schedule` dilimlerini ve
  `.github/workflows/youtube.yml` içindeki `cron` satırlarını **birlikte** azaltın, ör.
  günde yalnızca 1 Short (bkz. "Özelleştirme", Zamanlama). En az bir `cron` satırı kalmalı.

Çözümler:

- **Kilidi kaldırmanın tek yolu:** "YouTube API Services - Audit and Quota Extension" formu
  (<https://support.google.com/youtube/contact/yt_api_form>) ile projeniz için denetim
  (audit) başvurusu yapın. YouTube API Hizmetleri Şartları'na uyumunuzu inceleyen bu süreç
  **haftalar sürebilir** ve Google başvuruyu **reddedebilir**; onay garanti değildir.
  Denetim onaylandıktan sonra **yeni** yüklemeler `privacy_status` ayarına uyar; daha önce
  kilitlenmiş videolar kilitli kalır.
- **Denetim sonuçlanana kadar** bir videoyu yayınlamak isterseniz onu kendiniz yeniden
  yükleyin:
  1. YouTube Studio'da **İçerik** bölümünde videonun yanındaki **⋮** (Seçenekler) menüsünden
     **İndir** deyin.
  2. YouTube Studio'da **Oluştur > Video yükle** ile dosyayı yükleyin. Başlığı, açıklamayı
     ve etiketleri kilitli videodan kopyalayın.
  3. Yapay zekâ beyanını elle yapın: "Değiştirilmiş veya sentetik içerik" (Altered content)
     sorusuna **Evet**, kitle sorusuna "Hayır, çocuklara özel değil" deyin.
  4. Yayınladıktan sonra kilitli kopyayı silebilirsiniz.

### 2. Kota: günde 10.000 birim

- Varsayılan YouTube Data API kotası proje başına **günde 10.000 birimdir** ve gece yarısı
  (Pasifik saati) sıfırlanır.
- Bir yükleme (`videos.insert`) Google'ın belgelerinde uzun süre **1.600 birim** olarak
  geçti. Buna şunlar eklenir:
  - küçük resim (`thumbnails.set`): 50 birim;
  - ön kontrol (`channels.list`): 1 birim.
- Bu değerlerle günde **en fazla 6 yükleme** yapılabilir. Varsayılan 4 video günde
  yaklaşık 6.500 birim harcar.
- Google yükleme maliyetini düşürdüğünü belgelerine yazdı (1.600 yerine yaklaşık 100 birim).
  Bu README güvenli tarafta kalmak için eski, yüksek değerle hesaplar. Birim maliyetleri ve
  yükleme sınırları değişebilir; güncel değerleri Google'ın "Quota Calculator" sayfasından
  (<https://developers.google.com/youtube/v3/determine_quota_cost>) kontrol edin.
- Kanalın kendi günlük yükleme limiti de vardır (`uploadLimitExceeded`). Telefonla
  doğrulanmış kanallarda bu limit daha yüksektir.

### 3. Özel küçük resim ve 15 dakikadan uzun video için doğrulanmış kanal gerekir

- Özel thumbnail yükleyebilmek için kanalın telefonla doğrulanmış olması gerekir:
  <https://www.youtube.com/verify>.
- Doğrulanmamış kanallar **15 dakikadan uzun** video yükleyemez. Varsayılan uzun videolar
  (yaklaşık 7 dakika) bu sınırın altındadır; `long.target_words` değerini yaklaşık 2.200
  kelimenin üstüne çıkaracaksanız önce kanalı doğrulayın.
- Doğrulanmamış kanalda `thumbnails.set` başarısız olur. ytauto bunu **uyarı** olarak
  kaydeder; video YouTube'un otomatik küçük resmiyle yayında kalır.
- Shorts için özel küçük resim hiç yüklenmez.

### 4. Para kazanma politikası: "inauthentic" (özgün olmayan) içerik

YouTube İş Ortağı Programı (YPP), **seri üretilmiş, tekrarlayan veya özgün olmayan**
içeriği para kazanmaya uygun saymaz. Bu kategori Temmuz 2025'te "inauthentic content"
adıyla netleştirildi. Tamamen otomatik kanallar bu nedenle YPP incelemesinde reddedilme
riski taşır.

Uyum için öneriler:

- Videolar birbirinin şablon kopyası gibi görünmemeli. Konu çeşitliliğini koruyun ve
  `channel.niche` ile `channel.style` ayarlarını kanalınıza özgü kılın.
- Değer katın: gerçekleri **doğrulayın**, çünkü yapay zekâ hata yapabilir. Videoları
  yayınlamadan önce izleyin ve gerekirse düzeltin. Projeniz denetimden geçtikten sonra
  `privacy_status: "private"` ile yükleyip videoları izledikten sonra elle yayınlamak bu
  yüzden iyi bir alışkanlıktır.
- Günde çok sayıda video yerine kaliteye odaklanın. Zamanlamayı azaltmak çoğu zaman daha
  iyi sonuç verir.
- Telif: Pixabay ve Pexels lisansları görüntülerin videolarda ticari olarak kullanılmasına
  izin verir; kaynak gösterimi zorunlu olmasa da ytauto ekler. Güncel lisans koşullarını
  sitelerinden kontrol edin. Müzik klasörüne **yalnızca telifsiz** parçalar koyun.
- Yapay zekâ beyanı otomatik yapılır:
  - her yüklemede `status.containsSyntheticMedia = true` ("değiştirilmiş veya sentetik
    içerik" etiketi) gönderilir;
  - açıklamaya bir yapay zekâ bildirimi eklenir;
  - videolar "çocuklara özel değil" (`selfDeclaredMadeForKids: false`) olarak işaretlenir.
- YPP eşikleri (abone ve izlenme süresi) ve güncel kurallar için YouTube Yardım
  sayfalarını kontrol edin.

### 5. Maliyet

**Claude Opus 5.5:** girdi için $4, çıktı için $20 / milyon token.

- Bir senaryo yaklaşık 3 bin girdi ve 8-15 bin çıktı (düşünme dahil) tokenı kullanır.
- Hesap:
  - girdi: 3.000 × $4/1M ≈ **$0,01**;
  - çıktı: 8.000-15.000 × $20/1M ≈ **$0,16-0,30**.
- Yeniden denemeler ve kısaltma istekleriyle birlikte video başına **yaklaşık $0,20-0,35**
  hesaplayın. Günde 4 videoda bu ayda yaklaşık **$25-40** eder.
- Sihirbazın deneme videosu da bir Shorts kadar tutar (yaklaşık $0,1-0,2).
- `llm.effort` değerini düşürmek, örneğin `medium` yapmak, maliyeti azaltır.

**Diğer kalemler:**

- **Pixabay** ücretsizdir (60 saniyede 100 istek sınırı). **Pexels** de ücretsizdir ama
  yeni API anahtarı vermiyor.
- **edge-tts** ücretsizdir ama Microsoft Edge'in "sesli oku" servisini kullanan **resmî
  olmayan** bir uç noktadır. Microsoft bir gün değiştirirse veya engellerse seslendirme
  çalışmaz. Bu durumda:
  - `pip install -U edge-tts` ile güncelleyin; gerekirse `requirements.txt` içindeki sürüm
    aralığını değiştirin;
  - başka bir ses deneyin: `edge-tts --list-voices` komutu sesleri listeler, seçtiğinizi
    `config.yaml` içinde `tts.voice` olarak yazın, örneğin `en-US-EmmaMultilingualNeural`;
  - kalıcı bir çözüm gerekirse `src/ytauto/tts.py` modülünü ücretli, resmî bir TTS
    servisine uyarlayın.
- **GitHub Actions** herkese açık (public) depolarda standart runner'lar için ücretsizdir.
  Private depolarda planınızın aylık kotası kullanılır. GitHub Free'de:
  - **işlem kotası** ayda $12'lık kullanım, yani 2 çekirdekli standart Linux runner'da
    yaklaşık **2.000 dakika**. 2 çekirdekli runner'da yalnızca video oluşturma (render),
    9 dakikalık bir uzun video için yaklaşık **12 dakika** sürer. Stok sitelerinde yeterli
    video bulunamayan sahneler fotoğraflardan, yavaş bir yakınlaştırma efektiyle oluşturulur.
    Bu sahneler daha yavaş işlenir (2 çekirdekte saniyede yaklaşık 15 kare): 9 dakikalık bir
    videonun tamamı fotoğraflardan oluşursa yalnızca sahne adımı yaklaşık 18 dakika sürer.
    Bu süre yine de 90 dakikalık zaman aşımının çok altındadır. Kurulum, seslendirme ve
    indirmelerle birlikte bir uzun video çalıştırması yaklaşık 15-20 dakika, bir Short
    5-8 dakika tutar. Varsayılan günde 4 video (2 uzun + 2 Short) ayda yaklaşık
    1.200-1.700 dakika eder; bu, kotanın büyük kısmıdır. Kota biterse ödeme yöntemi
    tanımlı değilse çalıştırmalar durur. Depoyu public yapmak veya zamanlamadaki video
    sayısını azaltmak bu sorunu çözer.
  - **Artifact depolama alanı** yalnızca **500 MB**'tır (GitHub Packages ile ortak). Bir
    uzun videonun dosyası 250-400 MB tutar. Bu yüzden workflow videoyu yalnızca dry run'larda
    ve hata veren çalıştırmalarda ayrı bir artifact olarak yükler ve **1 gün** saklar; küçük
    dosyalar 7 gün kalır. Kullanım GitHub tarafında 6-12 saatte bir güncellenir. Alan
    dolarsa artifact yükleme adımı yalnızca uyarı verir, çalıştırma başarısız sayılmaz.
    Eski artifact'ları **Actions** sekmesinden silebilirsiniz.

  Kullanımı GitHub hesap ayarlarınızdaki **Billing and plans** bölümünden izleyin.

## Özelleştirme

Tüm ayarlar `config.yaml` dosyasındadır ve her ayarın yanında İngilizce/Türkçe açıklaması
vardır. Gizli anahtarlar bu dosyaya **yazılmaz**; her zaman ortam değişkenlerinden okunur.
Dosyayı GitHub'da düzenleyebilirsiniz (bkz. "Kurulumdan sonra").

- **Konu (niş):** `channel.niche`, `channel.audience`, `channel.style`. Örnek:
  `"mind-blowing science, space and history facts"`. Claude tüm konuları bu alan içinden
  seçer ve geçmişteki son 60 konuyu tekrar etmez. `channel.niche` sihirbazın 7. adımında
  da değiştirilebilir.
- **Ses:**
  - `tts.voice`: anlatım sesi. Sesleri listelemek için:
    `edge-tts --list-voices | grep en-` (Windows'ta: `edge-tts --list-voices`).
    Ses, `channel.language` diliyle uyumlu olmalıdır.
  - `tts.rate`: konuşma hızı, örneğin `"+5%"`.
- **Video uzunluğu:**
  - `long.target_words`: yaklaşık 150 kelime 1 dakikaya karşılık gelir. 15 dakikadan uzun
    videolar (yaklaşık 2.200 kelimeden fazlası) yalnızca telefonla doğrulanmış kanallara
    yüklenebilir (Kritik uyarı 3).
  - `short.target_words` ve `short.max_seconds` (varsayılan 58 sn).
- **Zamanlama:** `config.yaml` içindeki `schedule` (UTC saat -> `long`/`short`) ve
  `.github/workflows/youtube.yml` içindeki `cron` satırları **birlikte** güncellenmelidir.
  - Cron her zaman UTC'dir; Türkiye saati = UTC + 3.
  - GitHub zamanlanmış çalıştırmaları sıkça geç başlatır. `--format auto` en yakın dilimi
    seçtiği için gecikme sorun olmaz.
  - **3. uzun video eklemek için:** `config.yaml` içinde `# 22: long` satırının ve
    workflow'daki `# - cron: '7 22 * * *'` satırının başındaki `#` işaretini kaldırın.
    Bu günde 5 yükleme, eski 1.600 birimlik maliyetle yaklaşık 8.200 kota birimi demektir.
  - Kota sınırı nedeniyle günde 6 yüklemeyi aşmayın (Kritik uyarı 2).
- **Stok görüntü kaynakları:**
  - `media.providers`: kullanılacak siteler, tercih sırasıyla (varsayılan
    `["pixabay", "pexels"]`). Bir site yalnızca anahtarı (`PIXABAY_API_KEY` /
    `PEXELS_API_KEY`) tanımlıysa kullanılır. `[]` yalnızca üretilmiş arka planlar demektir.
  - `media.cache_dir`: arama önbelleğinin klasörü (varsayılan `.cache/stock`).
    Değiştirirseniz `.github/workflows/youtube.yml` içindeki iki `path: .cache/stock`
    satırını da değiştirin.
  - `media.cache_ttl_hours`: önbellek süresi. Pixabay kuralları gereği **24** bırakın;
    `0` önbelleği kapatır.
- **Fon müziği:**
  - `assets/music/` klasörüne **telifsiz** mp3, m4a, wav, ogg, opus veya flac dosyaları
    koyun. Örnek kaynaklar: YouTube Ses Kitaplığı, Pixabay Music. Lisans koşullarını
    kontrol edin.
  - Her videoda bu dosyalardan biri rastgele seçilir.
  - Ses seviyesi `render.music_volume` ile ayarlanır; `0` müziği kapatır.
  - Klasör boşsa video müziksiz yapılır.
- **Yazı tipi:** `render.font_file` (örneğin `assets/fonts/MyFont-Bold.ttf`) ve fontun aile
  adı olarak `render.font_name`. Bu ayarlar altyazılarda ve küçük resimde kullanılır.
- **Görünürlük ve kategori:** `channel.privacy_status` (`public`/`private`/`unlisted`),
  `channel.category_id`, `channel.default_hashtags`.
- **Kalite ve hız:** `render.crf` (düşük değer daha kaliteli ama daha büyük dosya demektir)
  ve `render.preset` (`veryfast` önerilir; `ultrafast` daha hızlıdır, kalitesi daha düşüktür).

## Sorun giderme

### Kurulum sihirbazı

Sihirbaz bir hata verirse sorunu giderip **sihirbazı tekrar çalıştırın**; tamamlanan adımlar
atlanır. Anlamadığınız bir hatada pencerenin ekran görüntüsünü Claude'a gönderin.

| Belirti | Neden / Çözüm |
|---|---|
| Windows: "scripts\kurulum.py bulunamadi" | ZIP dosyası çıkarılmadan çalıştırıldı. ZIP'e sağ tıklayıp **Tümünü ayıkla** deyin ve çıkan klasördeki `KURULUM.bat` dosyasına çift tıklayın. |
| Windows: programlar kurulduktan sonra hâlâ "bulunamadi" | Pencereyi kapatıp `KURULUM.bat` dosyasına tekrar çift tıklayın; olmazsa bilgisayarı yeniden başlatın. Python'u python.org'dan elle kurduysanız ve yine bulunamıyorsa Python kurulumunu tekrar çalıştırıp ilk ekrandaki **Add python.exe to PATH** kutusunu işaretleyin. |
| Windows: "Windows bilgisayarınızı korudu" | **Ek bilgi** (More info) > **Yine de çalıştır** (Run anyway). |
| macOS: `KURULUM.command` açılmıyor ("Apple doğrulayamadı" / "unidentified developer") | Sağ tık > **Aç**; macOS 15 ve sonrasında **Sistem Ayarları > Gizlilik ve Güvenlik > Yine de Aç**. Ya da Terminal'de `bash ` yazıp `kurulum.sh` dosyasını pencereye sürükleyin ve Enter'a basın. |
| macOS: "yetkiniz yok" / "appropriate access privileges" | Dosyanın çalıştırma izni kaybolmuş (ör. ZIP başka bir programla çıkarıldı). Terminal'de `bash ` yazıp `kurulum.sh` dosyasını pencereye sürükleyin ve Enter'a basın. |
| macOS: "Homebrew ile şimdi kurayım mı?" sorusu yok, programlar eksik | Homebrew kurulu değil. <https://brew.sh> adresindeki tek satırlık komutu Terminal'de çalıştırın (ekrandaki "Next steps" komutlarıyla birlikte), sonra sihirbazı tekrar başlatın; ya da programları ekranda yazan adreslerden tek tek kurun. |
| Linux: "Python ortamı (.venv) oluşturulamadı" | Debian/Ubuntu'da `venv` modülü ayrı pakettir: `sudo apt install python3-venv` (sihirbaz sürüme özel paket adını da yazar). |
| "Paketler yüklenemedi" | Sihirbaz pip çıktısına göre nedeni yazar. "Dosya yolu Windows için çok uzun": proje klasörünü kısa bir yere taşıyın (aşağıdaki satır). "Diskte yer kalmamış": yer açın. "İnternet bağlantınızı kontrol edip tekrar deneyin": bağlantıyı kontrol edin; antivirüs, VPN veya kurumsal ağ indirmeleri engelliyor olabilir. "Bir dosyaya yazılamadı": açık kalan diğer kurulum pencerelerini kapatın. Başka bir hatada ekran görüntüsünü Claude'a gönderin. |
| Windows: "Proje klasörünün yolu Windows için çok uzun" | Windows'ta uzun dosya yolu desteği kapalı ve klasörün yolu, paketlerin kurulabilmesi için çok uzun (ör. OneDrive'daki Masaüstü). Dosya Gezgini'nde klasörü kesip `C:` sürücüsüne yapıştırın, adını `ytauto` yapın (`C:\ytauto`) ve oradaki `KURULUM.bat` dosyasına çift tıklayın. |
| "GitHub CLI (gh) sürümünüz çok eski" | Sihirbaz en az gh 2.36 ister. Windows: Komut İstemi'nde `winget upgrade -e --id GitHub.cli` (veya <https://cli.github.com> adresinden yeni sürümü kurun); macOS: `brew upgrade gh`; Linux: dağıtımın eski paketi yerine GitHub'ın resmî paket deposundan kurun (<https://github.com/cli/cli/blob/trunk/docs/install_linux.md>). Sonra sihirbazı tekrar çalıştırın. |
| "GH_TOKEN ortam değişkeni ayarlı" (veya `GITHUB_TOKEN`) | Bu değişken ayarlıyken GitHub CLI tarayıcıyla giriş yapmaz. Değişkeni kaldırıp sihirbazı tekrar çalıştırın. |
| "GitHub girişi tamamlanmadı" | Tarayıcıdaki onay yarım kaldı. Sihirbazı tekrar çalıştırıp kodu girin ve **Authorize github** deyin. |
| "'workflow' izni" hatası | Sihirbazı tekrar çalıştırın ve izin isteğini tarayıcıda onaylayın; olmazsa terminalde `gh auth refresh -s workflow` çalıştırıp sihirbazı tekrar başlatın. |
| "reposunda yönetici yetkiniz yok" veya "ana dalı 'main' değil" | O repo kullanılamaz. Sihirbaz başka bir repo adı sorar. |
| "GitHub'daki dosyalar bu bilgisayardakilerle çakışıyor" | Aynı dosya (ör. `config.yaml`) hem GitHub'da hem bu bilgisayarda değiştirilmiş. Sihirbaz "GitHub'daki hâl kullanılsın mı?" diye sorar. `e` derseniz bu bilgisayardaki hâl `yedek-<tarih>` adlı bir yedek dala (branch) alınır, klasör GitHub'daki hâle getirilir ve sihirbaz devam eder; istediğiniz değişikliği sonra GitHub'da dosyayı düzenleyerek yapın. `h` (veya Enter) derseniz hiçbir şey değişmez ve sihirbaz durur; tekrar çalıştırınca aynı soru gelir. |
| Anthropic: "Anahtar geçersiz" | Anahtarın tamamını (`sk-ant-...`) kopyaladığınızdan emin olun; gerekirse yeni bir anahtar oluşturun. |
| Anthropic: "hesabınızda kredi yok" | Claude Console'da **Billing** bölümünden kredi yükleyin, sonra anahtarı tekrar yapıştırın. |
| Anthropic: "bu ayki kullanım sınırına ulaştı" | Anahtar doğru ama hesabın aylık harcama sınırı doldu. Claude Console'da **Billing** ve **Limits** bölümlerini kontrol edin (kredi yükleyerek sınır yükselebilir), sonra anahtarı tekrar yapıştırın. |
| "Pixabay anahtarı geçersiz" | <https://pixabay.com/api/docs/> sayfasında giriş yapmışken **key (required)** satırındaki değeri boşluksuz kopyalayın. |
| "Elinizde eski bir Pexels API anahtarı var mı?" | Pexels yeni anahtar vermiyor. Anahtarınız yoksa Enter (hayır) deyin; Pixabay yeterlidir. |
| Google: "Erişim engellendi" (Access blocked) veya `access_denied` | Uygulama hâlâ **Testing** durumunda. D adımını (**Publish app**) yapın, sihirbaz penceresinde Ctrl+C'ye basın (sihirbaz en geç bir saniye içinde durur) ve sihirbazı tekrar çalıştırın. İzin ekranında İptal dediyseniz tekrar deneyin. |
| "YouTube Data API v3, bu JSON dosyasının ait olduğu Google Cloud projesinde açık değil" (`accessNotConfigured`, `SERVICE_DISABLED`, "has not been used in project") | B adımı başka bir projede yapılmış veya atlanmış. Sihirbazın yazdığı adresi açın (JSON'un projesi seçili açılır) ve **Enable** (Etkinleştir) deyin. 1-2 dakika bekleyip sihirbazda `1` (tekrar dene) yazın. |
| "İndirdiğiniz JSON dosyası bulunamadı" | JSON dosyasını sihirbaz penceresine sürükleyip bırakın (veya tam yolunu yazın) ve Enter'a basın. Dosyayı indirmediyseniz E adımında yeni bir Desktop app istemcisi oluşturun. |
| macOS: "Terminal ... klasöründeki dosyalara erişmek istiyor" sorusu, "macOS bu dosyayı okumaya izin vermedi" veya JSON İndirilenler'de olduğu hâlde bulunamıyor | macOS'un gizlilik koruması. Soru çıkarsa **İzin Ver** (Allow) deyin. Daha önce **İzin Verme** dediyseniz: **Sistem Ayarları > Gizlilik ve Güvenlik > Dosyalar ve Klasörler > Terminal** altında **İndirilenler Klasörü** ve **Masaüstü Klasörü** anahtarlarını açın. Ya da JSON dosyasını Finder'da proje klasörüne (`KURULUM.command`'ın bulunduğu klasör) taşıyıp sihirbazda yalnızca Enter'a basın. |
| "Web application" istemcisi, `invalid_client`, `deleted_client` veya `redirect_uri_mismatch` | İstemci türü **Desktop app** olmalı ve silinmemiş olmalı. E adımındaki gibi yeni bir Desktop app istemcisi oluşturup JSON'unu indirin; sihirbazda "2 = başka bir JSON dosyası" seçeneğini kullanın. |
| "Bu Google hesabında YouTube kanalı yok" | Önce <https://www.youtube.com/create_channel> adresinden kanal açın veya tarayıcıda kanalın bağlı olduğu hesabı seçin. |
| "Google yenileme anahtarı vermedi" | <https://myaccount.google.com/permissions> adresinden ytauto erişimini kaldırıp tekrar deneyin. |
| "Bazı izinler verilmedi" | İzin ekranında **bütün** kutuları işaretleyin (Tümünü seç). |
| "Deneme çalıştırması başlatılamadı" veya "GitHub'da görünmedi" | Reponun **Actions** sekmesini açın; Actions kapalıysa **Settings > Actions > General** bölümünden açın. Sonra sihirbazı tekrar çalıştırın. |
| "Deneme çalıştırması başarısız oldu" | Sihirbazın yazdığı adresi açın ve kırmızı (X) işaretli adıma tıklayın. Hatanın ekran görüntüsünü Claude'a gönderin; sorunu giderince sihirbazı tekrar çalıştırın. Aşağıdaki tabloya da bakın. |
| "Video indirilemedi" | Çalıştırma sayfasının altındaki **Artifacts** bölümünden indirin (video dosyası 1 gün saklanır). |

### Çalıştırmalar (GitHub Actions)

| Belirti | Neden / Çözüm |
|---|---|
| `invalid_grant` / "Google rejected the YouTube refresh token" | Consent screen hâlâ **Testing** durumunda (7 gün kuralı), Google şifreniz değişti veya erişim kaldırıldı. Uygulamayı **In production** yapın, sonra **sihirbazı tekrar çalıştırın** ve "YouTube izni zaten kayıtlı. Yenilemek ister misiniz?" sorusuna `e` deyin (bkz. "Sihirbazı tekrar çalıştırmak"). Elle kurulumda: `scripts/get_refresh_token.py` ile yeni token alın ve `YT_REFRESH_TOKEN` secret'ını güncelleyin. |
| Videolar hep **private** ve görünürlükleri değiştirilemiyor | Kritik uyarı 1: proje denetimden geçmemiş, bu kilit YouTube Studio'dan kaldırılamaz. Denetim başvurusu yapın (haftalar sürebilir, reddedilebilir); o zamana kadar yayınlamak istediğiniz videoyu Studio'dan indirip kendiniz yeniden yükleyin. Kilitli videolar da Claude kredisi harcar: istemezseniz **Actions > YouTube video > "..." > Disable workflow** ile otomasyonu durdurun. |
| `quotaExceeded` | Günlük 10.000 birim doldu; gece yarısı (Pasifik saati) sıfırlanır. Zamanlamadaki yükleme sayısını azaltın. Daha fazla kota yalnızca "YouTube API Services - Audit and Quota Extension" formu (<https://support.google.com/youtube/contact/yt_api_form>) ile istenebilir; Google Cloud Console'daki kota sayfası YouTube Data API kotasını artırmaz. |
| `uploadLimitExceeded` | Kanalın günlük yükleme limiti doldu. 24 saat bekleyin; kanalı telefonla doğrulayın. |
| Küçük resim uyarısı ("Custom thumbnails need a verified channel") | Kanalı <https://www.youtube.com/verify> adresinden doğrulayın. Video yine de yayında kalır. |
| "No Anthropic credentials found" | `ANTHROPIC_API_KEY` secret'ı eksik veya adı yanlış yazılmış. Sihirbazı tekrar çalıştırarak ekleyebilirsiniz. |
| Claude 401 veya "credit balance is too low" | Anahtar geçersiz ya da Console hesabında kredi yok. Billing bölümünden kredi yükleyin; anahtarı değiştirmek için sihirbazı tekrar çalıştırın. |
| "narration is still too long" (Shorts) | Hız artırma ve kısaltma isteğine rağmen metin 58 sn'yi aştı. `short.target_words` değerini düşürün (ör. 110) veya `tts.rate` değerini artırın. |
| edge-tts hataları (`NoAudioReceived`, 403, bağlantı hataları) | Resmî olmayan servis geçici olarak erişilemiyor veya değişmiş. Çalıştırmayı tekrarlayın, `edge-tts` paketini güncelleyin, başka bir `tts.voice` deneyin. |
| Videolarda hep gradyan arka plan | Stok görüntü anahtarı yok veya geçersiz. `run.log` içinde "No stock footage API key is set" (anahtar yok) veya "Pixabay refused the API key" (anahtar yanlış) satırlarına bakın. Sihirbazı tekrar çalıştırıp Pixabay anahtarını ekleyin veya değiştirin ya da `PIXABAY_API_KEY` secret'ını elle güncelleyin. Pixabay sınırı (60 saniyede 100 istek) aşılırsa ytauto bekler; sınır sürekli aşılırsa o çalıştırmada Pixabay'i kapatıp sıradaki kaynağa geçer. `media.providers` listesinin boş olmadığından da emin olun. |
| "ffmpeg/ffprobe not found" veya "no 'ass' filter" | ffmpeg'i libass desteğiyle kurun (Ubuntu: `sudo apt-get install ffmpeg`; macOS'ta Homebrew ffmpeg derlemesinin libass içerdiğinden emin olun). Kontrol için `python -m ytauto check --skip-youtube` çalıştırın. |
| "Commit the video history" adımında push hatası (403) | **Settings > Actions > General > Workflow permissions** ayarını **Read and write** yapın. `main` dalında push'u engelleyen bir branch protection kuralı varsa `github-actions[bot]`'a izin verin. |
| Zamanlanmış çalıştırmalar başlamıyor | Zamanlama yalnızca **varsayılan daldaki** workflow için çalışır. GitHub, public depolarda 60 gün hiç etkinlik olmazsa zamanlanmış workflow'ları otomatik kapatır; **Actions** sekmesinden yeniden etkinleştirin. Başarılı yüklemelerin history commit'leri depoyu genellikle etkin tutar. |
| Çalıştırma 90 dakikada zaman aşımına uğruyor | `long.target_words` değerini düşürün veya `render.preset` olarak daha hızlı bir değer seçin (ör. `superfast`). |
| Aynı anda iki çalıştırma | Workflow `concurrency: ytauto` ve `queue: max` kullanır: aynı anda tek çalıştırma çalışır, sonradan başlayanlar sırayla bekler ve çalışan iptal edilmez. (`queue: max` olmadan GitHub yalnızca **bir** çalıştırmanın beklemesine izin verir; yeni bekleyen eskisini iptal eder ve bir video atlanır.) Bekleyen çalıştırma, başladığı anda dalın en güncel hâlini alır, yani önceki çalıştırmanın `data/history.json` kaydını görür. "Commit the video history" adımı, çalıştırmanın yeni kaydını dalın en güncel history dosyasına ekler (`python -m ytauto merge-history`); iki çalıştırmanın kayıtları çakışmaz ve kaybolmaz. |
| "Artifact storage quota has been hit" uyarısı | Artifact depolama alanı dolu (GitHub Free, private depo: 500 MB). Video yine yüklenir ve çalıştırma başarılı sayılır; yalnızca o çalıştırmanın dosyaları saklanmaz. **Actions** sekmesinden eski artifact'ları silin; kullanım 6-12 saat içinde güncellenir. |
| Ayrıntılı günlük gerekiyor | Artifact içindeki `output/<run_id>/run.log` dosyasına bakın. Yerelde `python -m ytauto -v run ...` kullanın. |

Sonuç JSON'u (`video_id` ve `url` dahil) workflow günlüğünde, özet tablo ise **Summary**
sayfasında yer alır. Başka workflow adımları sonuçları `steps.run.outputs` üzerinden
okuyabilir: `status`, `run_id`, `format`, `dry_run`, `title`, `url`, `video_id`.

## Geliştirme

- Kod `src/ytauto/` altındadır. Modüller arasındaki sözleşme `SPEC.md` dosyasında anlatılır.
  Paylaşılan veri tipleri `models.py`, yapılandırma `config.py` içindedir.
- Kurulum sihirbazı `scripts/kurulum.py` dosyasıdır (Python 3.10+). `KURULUM.bat`
  (Windows), `KURULUM.command` (macOS) ve `kurulum.sh` (Linux/macOS) yalnızca gerekli
  programları bulup sihirbazı başlatır. `.gitattributes`, bu dosyaların satır sonlarını
  sabitler (`.bat` için CRLF, diğerleri için LF). `scripts/get_refresh_token.py`, elle
  kurulumdaki YouTube token betiğidir; sihirbaz da onun izin listesini ve JSON kontrolünü
  kullanır.
- Testler tamamen çevrimdışıdır. Claude, edge-tts, Pixabay, Pexels ve YouTube taklit (mock)
  edilir; ffmpeg ile video oluşturma ise gerçekten test edilir. Sihirbazın testleri
  (`tests/test_kurulum.py`) sahte bir `gh` programı ve "GitHub" yerine yerel git depolarıyla
  çalışır:

  ```bash
  PYTHONPATH=src python -m pytest -q
  ```

- `.github/workflows/tests.yml` testleri her push ve pull request'te Python 3.11, 3.12 ve
  3.13 ile çalıştırır.
