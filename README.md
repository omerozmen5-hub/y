# ytauto: tam otomatik "yüzsüz" YouTube kanalı

ytauto, GitHub Actions üzerinde zamanlanmış olarak çalışır ve her çalıştırmada insan
müdahalesi olmadan bir İngilizce YouTube videosu üretip yükler.

**Varsayılan ayarlarla hiçbir ücret ödemezsiniz.** Kullanılan her servisin ücretsiz
kullanımı yeterlidir ve hiçbir yere kredi kartı girmezsiniz. Ayrıntılar "Maliyet"
bölümündedir.

Her çalıştırmada şunlar olur:

1. Google'ın yapay zekâsı **Gemini** (ücretsiz kullanım, "free tier") kanalın konusu içinde
   **daha önce işlenmemiş** bir konu seçer ve senaryoyu yazar: başlık, açıklama, etiketler,
   sahneler, küçük resim metni. Bir Gemini modelinin günlük ücretsiz kotası dolarsa sıradaki
   Gemini modeli yazar.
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
     0. YouTube kimlik bilgileri ön kontrolü (gerçek yüklemede; senaryo yazılmadan önce)
     1. history.py    data/history.json -> son 60 konu ("bunları tekrar etme")
     2. llm.py        senaryo yazarı (JSON şema, pydantic ile doğrulama) -> VideoScript
        gemini.py     Gemini, ücretsiz: gemini-4-hydrogen -> gemini-3.8-flash
                      -> gemini-3.5-flash-lite (kotası dolan model atlanır);
                      Claude yalnızca llm.providers'a eklenirse ve ANTHROPIC_API_KEY
                      tanımlıysa (isteğe bağlı, ücretli; varsayılan: hiç kullanılmaz)
     3. tts.py        edge-tts -> sahne başına mp3 + kelime zamanlamaları
                      Shorts 58 sn'yi aşarsa: hız +10% -> +20% -> yapay zekâdan daha kısa metin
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
| `script.json`    | Yapay zekânın (varsayılan olarak Gemini) yazdığı senaryo       |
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
(Google Cloud adımları 5-10 dakika, deneme videosu 5-10 dakika). Gereken her şey
ücretsizdir; hiçbir adımda kredi kartı veya ödeme bilgisi istenmez.

### Gerekenler

- İnternete bağlı, tarayıcısı olan bir bilgisayar: Windows 10/11, macOS veya Linux.
- Bir **GitHub** hesabı. Yoksa sihirbazın açtığı giriş sayfasından ücretsiz açabilirsiniz.
- Bir **Google hesabı** ve bu hesaba ait bir **YouTube kanalı**. Kanalınız yoksa önce
  <https://www.youtube.com/create_channel> adresinden açın. Ücretsiz **Gemini API
  anahtarı** da bir Google hesabıyla (aynı hesap olabilir) sihirbaz sırasında alınır.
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

Sorulardaki büyük harf, yalnızca Enter'a basınca seçilecek cevaptır: `(E/h)` = Enter evet
demektir, `(e/H)` = Enter hayır demektir.

**Anahtarları yapıştırmak:** Anahtarı tarayıcıda kopyalayın, sihirbaza yapıştırıp Enter'a
basın. Yapıştırmak için Windows'ta **Ctrl+V** veya farenin sağ tuşu, macOS'ta **Cmd+V**,
Linux'ta **Ctrl+Shift+V** veya farenin sağ tuşu.

- Windows'ta yapıştırdığınız her karakter ekranda `*` olarak görünür. macOS ve Linux'ta
  Python sürümüne göre ya `*` görünür ya da güvenlik için **hiçbir şey görünmez**, imleç de
  kıpırdamaz; bu normaldir. Sihirbaz sorudan hemen önce hangisinin geçerli olduğunu yazar.
- **En kolay yol:** Anahtarı kopyaladıktan sonra sihirbazda **yalnızca Enter**'a basın.
  Sihirbaz anahtarı panodan (clipboard) kendisi alır, başını ve sonunu gösterir ve
  "Panodaki bu anahtar kullanılsın mı?" diye sorar; Enter (evet) deyin.
- Sihirbaz anahtarı hiçbir zaman tam göstermez; yalnızca başını, sonunu ve uzunluğunu
  yazar, örneğin `Alındı: AIza...AbCd (39 karakter)`. Kopyalarken gelen boşluklar,
  tırnaklar ve satır sonları kendiliğinden temizlenir.
- `Yalnızca N karakter alındı` uyarısı yapıştırmanın çalışmadığını gösterir. Farenin sağ
  tuşuyla yapıştırmayı deneyin ya da anahtarı yeniden kopyalayıp yalnızca Enter'a basın.

Adımlar:

1. **Gerekli programlar:** sizden bir şey istenmez; Python, Git ve GitHub CLI kontrol edilir.
2. **GitHub girişi:**
   - Enter'a basın. "Authenticate Git with your GitHub credentials?" sorulursa Enter (Yes).
   - Ekranda 8 karakterlik bir kod çıkar ("one-time code", ör. `ABCD-1234`). "Press Enter to
     open ... in your browser" yazınca Enter'a basın; açılan sayfada giriş yapın (hesabınız
     yoksa açın), kodu girin ve **Authorize github** deyin.
   - Gösterilen GitHub hesabını onaylayın. Sihirbaz isterse aynı işlemi bir kez daha,
     `workflow` izni için yapın.
3. **GitHub deposu (repo):**
   - Bu klasör henüz bir repoya bağlı değilse sihirbaz hesabınızda **daha önce bu sihirbazla
     kurulmuş** bir repo arar (açıklaması "Otomatik YouTube kanalı (ytauto)" olan repolar).
     Bulursa "Daha önce kurduğunuz repo bulundu: ..." yazar ve "Repo adı" sorusunda onu
     önerir. Yalnızca Enter'a basarsanız o repo yeni sürüme **güncellenir** (bkz. "Yeni
     sürümü kurmak"); yeni bir repo için başka bir ad yazın.
   - Bulamazsa: Repo adı için Enter'a basarsanız `youtube-otomasyon` olur, isterseniz başka
     bir ad yazın.
   - Yeni repoda "Public olsun mu? (önerilen)" sorulur: Enter = **public**. Seçimin anlamı
     için aşağıdaki "Public mi, private mi?" bölümüne bakın.
   - Seçtiğiniz repo başka bir klasörden bu sihirbazla kurulmuşsa (ör. yeni bir sürümü
     kuruyorsanız) "Güncellensin mi?" diye sorar: Enter (evet). Kanalın video geçmişi,
     `config.yaml` ayarlarınız ve GitHub'a kaydettiğiniz anahtarlar korunur.
   - Bu adda dolu ve bu projeyle ilgisi olmayan bir repo zaten varsa sihirbaz ona dokunmaz.
     Yalnızca repo adını aynen yazarak onaylarsanız içeriğini bu projeyle değiştirir
     (eski hâli repo geçmişinde kalır, zorla üzerine yazma yapılmaz).
4. **Gemini API anahtarı** (`GEMINI_API_KEY`; ücretsiz, zorunlu). Videoların metnini Gemini
   yazar:
   - Sihirbaz <https://aistudio.google.com/apikey> sayfasını açar. Google hesabınızla giriş
     yapın (YouTube kanalınızın hesabı da olabilir). Kullanım şartlarını onaylamanız
     istenirse onaylayın.
   - API anahtarı oluşturan düğmeye basın ("Create API key"; yazısı biraz farklı olabilir).
     Proje sorulursa **yeni bir proje** oluşturun (ör. `ytauto-gemini`). Faturalandırması
     (billing) açık bir projeyi **seçmeyin** (ör. daha önce Google Cloud deneme sürümü veya
     ödeme için kullandığınız bir proje): o projede Gemini kullanımı ücretli olur.
   - Oluşan anahtarı yanındaki kopyala simgesiyle kopyalayın ve sihirbaza yapıştırın (ya da
     yalnızca Enter'a basın). Gemini anahtarları genellikle `AIza` veya `AQ.` ile başlar.
   - **ÖNEMLİ: Faturalandırma hesabı (billing) EKLEMEYİN**, "Upgrade" / "Set up billing"
     düğmelerine basmayın. Eklenirse kullanım ücretli olabilir; eklemediğiniz sürece ücret
     çıkmaz.
   - Sihirbaz anahtarı iki küçük istekle dener: model listesi ve tek kelimelik bir deneme
     isteği (ücretsiz kotadan 1 istek). Anahtar geçersizse, Google bu hesaba ücretsiz
     kullanım hakkı vermiyorsa (`limit: 0`) veya bulunduğunuz yerden hizmet vermiyorsa ne
     yapmanız gerektiğini yazar (bkz. "Sorun giderme").
   - Bu adım atlanamaz: anahtar olmadan video yazılamaz.
   - Not: Ücretsiz kullanımda Google, gönderilen istekleri ve yanıtları ürünlerini
     geliştirmek için kullanabilir. Herkese açık video metinleri için bu sorun değildir.
   - GitHub'da eski bir `ANTHROPIC_API_KEY` (Claude) secret'ı varsa (Claude'un senaryo
     yazdığı eski bir sürümden kalmıştır) sihirbaz onu silmeyi önerir: "Ücretli Claude
     anahtarı GitHub'dan silinsin mi?" sorusuna Enter (evet) deyin. Claude **ücretlidir**;
     senaryoları artık Gemini yazdığı için bu anahtara gerek yoktur. Silmezseniz anahtar
     durur ama `config.yaml` içinde `llm.providers` listesine `anthropic` eklemediğiniz
     sürece kullanılmaz. Silme olmazsa sihirbaz, anahtarı elle nasıl sileceğinizi yazar
     (`https://github.com/<kullanıcı>/<repo>/settings/secrets/actions` sayfasında
     `ANTHROPIC_API_KEY` satırındaki çöp kutusu simgesi).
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
   Google hesabındaysa o hesapla giriş yapın. Sayfalar İngilizce olabilir. Bu adımlar da
   ücretsizdir; Google Cloud'da faturalandırma gerekmez.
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
     Shorts videosu üretilir ama **YouTube'a yüklenmez**. 5-10 dakika sürer ve ücretsizdir
     (Gemini'nin ücretsiz kotasından 1 istek kullanır). Bitince video
     `output/deneme-<çalıştırma no>/` klasörüne iner ve açılır. Bu sırada pencereyi
     kapatmayın.

### 3. Sihirbazın kendisinin yaptıkları

- Proje için ayrı bir Python ortamı (`.venv`) kurar; bilgisayarınızdaki diğer Python
  kurulumlarına dokunmaz.
- Proje klasörünü bir git deposu yapar, GitHub'da repoyu oluşturur (veya daha önce kurduğunuz
  repoyu günceller) ve kodu yükler. Asla zorla yükleme (force push) yapmaz; GitHub'daki yeni
  kayıtları (ör. botun video geçmişi) önce alır.
- `kurulum.sh` ve `KURULUM.command` dosyalarını GitHub'a her zaman çalıştırılabilir olarak
  kaydeder (Windows'tan yüklense bile); böylece GitHub'dan indirilen bir kopyada da Mac'te
  `KURULUM.command` çift tıklamayla açılır.
- Her anahtarı kaydetmeden önce gerçekten çalıştığını test eder.
- Bütün anahtarları GitHub Secrets'a şifreli kaydeder (secret adları aşağıdaki tablodaki
  gibidir). Anahtarlar diske yazılmaz, ekrana basılmaz ve komut satırında görünmez.
- Claude anahtarını (`ANTHROPIC_API_KEY`) hiç sormaz. Eski bir kurulumdan kalmışsa silmeyi
  önerir; silinmezse ne zaman ücret çıkabileceğini yazar.
- YouTube iznini alır ve videoların yükleneceği kanalı gösterir (YouTube kotasından 1 birim).
- Kanal konusunu değiştirdiyseniz `config.yaml` dosyasındaki `channel.niche` satırını
  günceller ve GitHub'a yükler.
- Deneme çalıştırmasını başlatır, bitene kadar izler, videoyu indirip açar. Deneme başarısız
  olursa çalıştırmanın adresini ve hata veren adımların adlarını yazar. Deneme videosunun
  senaryosunu Gemini değil ücretli Claude yazdıysa denemeyi başarılı saymaz ve bunu yazar.
- Sonunda bir özet gösterir: repo ve Actions adresleri, video saatleri (Türkiye saati ve
  UTC), maliyet ("MALİYET: Bu kurulumla aylık ücret 0"; ücretli Claude kullanılabilecek
  durumdaysa bunun yerine "MALİYET: Ücret çıkabilir" uyarısı) ve aşağıdaki önemli uyarılar.

### 4. Kurulumdan sonra

- Videolar bundan sonra zamanlama saatlerinde **kendiliğinden** üretilir ve yüklenir; ilk
  gerçek yükleme bir sonraki zamanlama saatinde olur. Durdurmak için: GitHub'da
  **Actions > YouTube video > "..." > Disable workflow**; yeniden başlatmak için
  **Enable workflow**.
- Google, denetimden geçmemiş yeni API projelerinin yüklediği videoları **gizli (private)
  olarak kilitler** ve bu kilit YouTube Studio'dan kaldırılamaz (Kritik uyarı 1). Kilidi
  kaldırmak için denetim (audit) başvurusu yapın; denetim haftalar sürebilir ve Google
  başvuruyu reddedebilir. Bu sürede de videolar üretilir ama kimse göremez. Varsayılan
  ayarlarla bunun ücreti yoktur, ama Gemini kotası ve (private repoda) GitHub Actions
  dakikaları boşa harcanır. Bunu istemezseniz otomasyonu yukarıdaki gibi durdurun
  (**Disable workflow**). Diğer seçenekler Kritik uyarı 1'de.
- Gemini'nin günlük ücretsiz kotası bazen dolabilir. O zaman o saatin videosu atlanır ve
  **Actions** sekmesinde kırmızı (başarısız) bir çalıştırma görünür; GitHub size e-posta da
  gönderebilir. Bu zararsızdır ve ücret çıkarmaz; sonraki çalıştırma kendiliğinden dener
  (bkz. "Maliyet").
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
  kimlik bilgileri ön kontrolünde, senaryo yazılmadan durur.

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
- **Bir anahtarı değiştirmek** (ör. yeni bir Gemini veya Pixabay anahtarı): ilgili soruya
  (ör. "GEMINI_API_KEY zaten kayıtlı." sonrasındaki "Değiştirmek ister misiniz?") `e` deyin.
- **Kanal konusunu değiştirmek** ve bilgisayarınızda yaptığınız değişiklikleri GitHub'a
  yüklemek.
- **Yeni bir sürümü kurmak:** aşağıdaki bölüme bakın.

## Yeni sürümü kurmak (mevcut kurulumu güncellemek)

Daha önce bu sihirbazla kurduğunuz bir kanalı yeni sürüme geçirmek için baştan kurulum
yapmanız gerekmez. Kanalın video geçmişi, ayarlarınız ve GitHub'daki anahtarlarınız korunur.

1. Yeni sürümün ZIP dosyasını indirin ve eski klasörden **ayrı, yeni bir klasöre** çıkarın
   (Windows: ZIP'e sağ tıklayıp **Tümünü ayıkla**; macOS: ZIP'e çift tıklayın). Eski
   klasörün içine veya üzerine çıkarmayın; eski ve yeni dosyalar karışabilir.
2. Yeni klasörde sihirbazı başlatın: Windows'ta `KURULUM.bat`, macOS'ta `KURULUM.command`,
   Linux'ta `bash kurulum.sh` (bkz. "1. Sihirbazı başlatın").
3. GitHub girişini onaylayın.
4. 3. adımda sihirbaz eski reponuzu bulur: "Daha önce kurduğunuz repo bulundu: ..."
   "Repo adı" sorusunda **yalnızca Enter**'a basın.
5. "Güncellensin mi?" sorusuna `e` deyin (Enter da evet demektir). Sihirbaz şunları yapar:
   - Repoyu yeni sürüme günceller. Eski sürüm repo geçmişinde durmaya devam eder; zorla
     yükleme (force push) yapılmaz.
   - Kanalın video geçmişini (`data/history.json`) korur; eski konular tekrar seçilmez.
   - `config.yaml`: GitHub'da hiç değiştirilmediyse yeni sürümdeki kullanılır ("config.yaml
     GitHub'da hiç değiştirilmemiş; yeni sürümdeki kullanılıyor."). GitHub'da değiştirdiyseniz
     (ör. kanal konusu) değişiklikleriniz yeni dosyaya taşınır; taşınamazsa GitHub'daki hâli
     olduğu gibi korunur. Sihirbaz hangisini yaptığını yazar. Karşılaştırmada GitHub'daki
     sürümün `scripts/config.default.yaml` dosyası (o sürümün hiç değiştirilmemiş
     `config.yaml` kopyası) esas alınır; bu dosyayı düzenlemeyin. Eski bir `config.yaml` da
     çalışır: içindeki eski `llm.model`, `llm.effort` ve `llm.max_tokens` satırları yalnızca
     isteğe bağlı Claude'un ayarı sayılır; eski dosyada `llm.providers` olmadığı için
     senaryoları yalnızca Gemini yazar ve Claude hiç kullanılmaz.
   - GitHub'a kaydettiğiniz anahtarlara (secret'lara) bu adımda dokunmaz.
   - Repo zaten bu sürümdeyse "GitHub'daki repo zaten bu sürümde." yazar.
6. Sonraki adımlarda kayıtlı anahtarlar için "Değiştirmek ister misiniz?" ve "YouTube izni
   zaten kayıtlı." sonrasındaki "Yenilemek ister misiniz?" sorularına Enter (hayır) deyin.
   - Senaryoları **Claude'un yazdığı eski bir sürümden** geliyorsanız 4. adımda ücretsiz
     **Gemini anahtarını** girin. Ardından sihirbaz "Ücretli Claude anahtarı GitHub'dan
     silinsin mi?" diye sorar: Enter (evet) deyin. Claude ücretlidir; senaryoları artık
     Gemini yazar.
7. Deneme videosuyla güncellemenin çalıştığını görün. Deneme videosunun senaryosunu Gemini
   değil ücretli Claude yazdıysa sihirbaz denemeyi başarılı saymaz ve bunu yazar. Sonra
   eski klasörü silebilirsiniz.

"Güncellensin mi?" sorusuna `h` derseniz repoya dokunulmaz ve sihirbaz başka bir repo adı
sorar. Eski repo önerilmezse (ör. repo açıklamasını değiştirdiyseniz) "Repo adı" sorusuna
adını aynen yazın; sihirbaz onun bir ytauto reposu olduğunu görür ve yine "Güncellensin mi?"
diye sorar.

## Maliyet: varsayılan ayarlarla 0 $

Bu kurulumla aylık ücret **0**'dır. Her parça ücretsiz kullanımla çalışır ve hiçbir adımda
kredi kartı istenmez.

| Parça | Ne yapar | Ücret | Sınır |
|---|---|---|---|
| Google Gemini API | Senaryoyu yazar | Ücretsiz (free tier) | Model başına günlük istek kotası (aşağıda) |
| edge-tts (Microsoft) | Seslendirme | Ücretsiz | Resmî olmayan servis; ara sıra kesinti olabilir |
| Pixabay | Stok video ve fotoğraf | Ücretsiz | 60 saniyede 100 istek |
| Pexels (isteğe bağlı) | İkinci stok kaynağı | Ücretsiz | Yeni anahtar verilmiyor |
| YouTube Data API ve Google Cloud projesi | Yükleme | Ücretsiz; faturalandırma gerekmez | Günde 10.000 kota birimi (Kritik uyarı 2) |
| GitHub Actions | Videoyu üreten bilgisayar | Public repoda ücretsiz | Private repoda GitHub Free ile ayda yaklaşık 2.000 dakika |
| ffmpeg, Python paketleri, yazı tipi | Video oluşturma | Ücretsiz | - |

### Gemini'nin ücretsiz kotası

- Google ücretsiz kotayı **model başına** ve **Google projesi başına** uygular; aynı projede
  ikinci bir anahtar açmak kota artırmaz. Günlük kota Pasifik saatiyle gece yarısı
  yenilenir: Türkiye saatiyle 11:00, ABD'de yaz saati uygulanırken 10:00.
- Google model başına sayıları artık açıkça yayımlamıyor; kendi sınırlarınızı AI Studio'da
  görebilirsiniz. Aralık 2026'da başka kaynakların bildirdiği yaklaşık değerler şunlardır
  (Google bunları değiştirebilir):

  | Model (deneme sırası) | Günlük istek | Dakikalık istek |
  |---|---|---|
  | `gemini-4-hydrogen` | yaklaşık 20 | yaklaşık 5 |
  | `gemini-3.8-flash` | yaklaşık 20 | yaklaşık 5 |
  | `gemini-3.5-flash-lite` | yaklaşık 500 | yaklaşık 15 |

- Varsayılan günde 4 video normalde günde 4 istek kullanır (bir yanıt kullanılamazsa aynı
  video için birkaç istek daha gidebilir). Bu, en küçük kotanın bile altındadır. Sihirbaz anahtar
  testi için 1, deneme videosu için 1 istek daha kullanır. `ytauto check` yalnızca model
  listesini ister; senaryo kotası harcamaz.
- **Yedek sırası:** Bir modelin günlük kotası dolarsa (veya model hata verirse) aynı
  çalıştırmada sıradaki model yazar: `gemini-4-hydrogen` -> `gemini-3.8-flash` ->
  `gemini-3.5-flash-lite`. Dakikalık sınıra takılırsa ytauto Google'ın söylediği kadar
  bekleyip tekrar dener. Sıra `config.yaml` içindeki `llm.gemini.models` ile değiştirilebilir.
- Üç modelin de günlük kotası dolarsa o çalıştırma durur ve o saatin videosu atlanır
  (günlükte "Gemini's free daily quota is used up for every configured model" yazar).
  Hiçbir şey bozulmamıştır ve **ücret çıkmaz**: ücretsiz kullanımda kota dolunca Google
  yalnızca isteği reddeder. Sonraki zamanlanmış çalıştırma kendiliğinden tekrar dener.
  Claude'u kendiniz açmadıysanız (aşağıya bakın) Claude da devreye girmez.
- **`limit: 0` günlük kotanın dolması değildir.** Google bazı hesaplara veya projelere bir
  model için hiç ücretsiz kota vermez (`limit: 0`); beklemek bunu düzeltmez. Hiçbir model
  için ücretsiz kota yoksa günlükte "Google gives this Gemini key no free quota for any
  configured model" yazar: <https://aistudio.google.com/apikey> adresinde **yeni bir
  projede** (veya başka bir Google hesabıyla) yeni bir anahtar oluşturun ve sihirbazla
  kaydedin. Faturalandırma eklemeyin.
- ytauto bir senaryo isteği için Gemini'yi en fazla 25 dakika bekler (bütün modeller ve
  yeniden denemeler dahil). Google'ın sunucuları o kadar yavaşsa çalıştırma durur ("Gemini
  did not finish the script within 25 minutes"); sonraki çalıştırma tekrar dener.
- Ücretsiz kullanımda Google, gönderilen istekleri ve yanıtları ürünlerini geliştirmek için
  kullanabilir. ytauto yalnızca kanal ayarlarını (konu, hedef kitle, üslup), son videoların
  konularını ve senaryo isteğini gönderir; `config.yaml` içine kişisel veya gizli bilgi
  yazmayın.

### Ne zaman para ödersiniz?

Yalnızca şunlardan birini yaparsanız:

1. **AI Studio'da veya Google Cloud'da faturalandırma (billing) eklerseniz.** Gemini
   anahtarının projesine bir faturalandırma hesabı bağlamak ("Upgrade", "Set up billing")
   projeyi ücretli kullanıma geçirir; ondan sonraki istekler ücretlendirilebilir. YouTube
   için oluşturduğunuz Google Cloud projesinde de faturalandırma gerekmez. Kota yetmezse
   faturalandırma eklemek yerine zamanlamadaki video sayısını azaltın (bkz. "Özelleştirme").
   Gemini anahtarını **faturalandırması zaten açık bir projede** (ör. daha önce Google Cloud
   deneme sürümü veya ödeme için kullandığınız bir projede) oluşturursanız da durum aynıdır:
   anahtarı her zaman **yeni bir projede** oluşturun.
2. **Claude'u kendiniz açarsanız:** `config.yaml` içinde `llm.providers` listesine
   `anthropic` ekleyip `ANTHROPIC_API_KEY` secret'ını tanımlarsanız. O zaman Gemini bir
   videoyu yazamadığında (ör. günlük kota dolunca) senaryoyu Claude yazar ve Anthropic
   hesabınızdan ücret alınır: Claude'un yazdığı video başına yaklaşık 0,20-0,35 $.
   Varsayılan ayarlarda (`["gemini"]`) Claude hiç kullanılmaz; eski bir kurulumdan kalan
   `ANTHROPIC_API_KEY` secret'ı tek başına ücret çıkarmaz (sihirbaz yine de silmeyi önerir).
   Claude açıkken bile Gemini anahtarı reddedilirse, Gemini bulunulan yerde kullanılamıyorsa
   veya hiçbir modelin ücretsiz kotası yoksa (`limit: 0`) Claude devreye girmez: bunlar
   düzeltilmesi gereken sorunlardır ve Claude her videoyu ücretli yazardı. Claude bir
   senaryo yazdığında Actions'ta çalıştırmanın sayfasında "Paid script" uyarısı ve özet
   tablosunda "Script written by" satırı görünür.
3. **Private repoda GitHub'a ödeme yöntemi tanımlarsanız.** Aylık ücretsiz dakikalar
   biterse, ödeme yöntemi tanımlı değilse çalıştırmalar yalnızca durur; ücret çıkmaz. Public
   repoda bu sınır yoktur (bkz. "Public mi, private mi?").

### GitHub Actions dakikaları ve depolama (private repolar)

**GitHub Actions** herkese açık (public) depolarda standart runner'lar için ücretsizdir.
Private depolarda planınızın aylık kotası kullanılır. GitHub Free'de:

- **İşlem kotası** ayda $12'lık kullanım, yani 2 çekirdekli standart Linux runner'da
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

### edge-tts (seslendirme)

edge-tts ücretsizdir ama Microsoft Edge'in "sesli oku" servisini kullanan **resmî olmayan**
bir uç noktadır. Microsoft servisi zaman zaman değiştirir: Ekim 2026'dan beri edge-tts'in
**7.3.0'dan eski sürümleri çalışmıyor**. ytauto **7.4.2 ve sonrasını** kullanır
(`requirements.txt`: `edge-tts>=7.4.2,<8`). Workflow
her çalıştırmada izin verilen en yeni sürümü kendisi kurar (`pip install --upgrade`) ve
kurduğu sürümü "Install Python packages" adımının günlüğüne yazar (ör. `edge-tts 7.4.2`).
Seslendirme bir gün çalışmazsa "Sorun giderme" bölümündeki edge-tts satırına bakın.

## Elle kurulum (ileri seviye)

Sihirbazın yaptığı her şeyi elle de yapabilirsiniz. Bu bölüm, sihirbazı kullanamayanlar
veya adımları kendisi yapmak isteyenler içindir.

Gerekenler: bir GitHub hesabı; bir Google hesabı ve bu hesaba ait YouTube kanalı; yerelde
Python 3.11+ (yalnızca d) adımındaki token'ı almak ve isteğe bağlı yerel testler için).
Ödeme bilgisi gerekmez.

### a) Gemini API anahtarı (`GEMINI_API_KEY`, ücretsiz)

1. <https://aistudio.google.com/apikey> adresinde Google hesabınızla giriş yapın ve
   istenirse kullanım şartlarını onaylayın.
2. Bir API anahtarı oluşturun ("Create API key"; proje sorulursa **yeni bir proje**
   oluşturun, faturalandırması açık bir projeyi seçmeyin) ve kopyalayın. Bu anahtar GitHub
   secret'ı `GEMINI_API_KEY` olacak.
3. **Faturalandırma (billing) eklemeyin.** Ücretsiz kullanım yeterlidir (bkz. "Maliyet").
4. İsterseniz anahtarı yerelde deneyin (bkz. "Yerelde çalıştırma"):
   `python -m ytauto check --skip-youtube`. `Gemini API` satırı
   `[OK  ] Gemini API: key works; models available: ...` olmalıdır.

> **İsteğe bağlı ve ÜCRETLİ: Claude (`ANTHROPIC_API_KEY`).** ytauto senaryoyu Anthropic'in
> Claude modeliyle de yazabilir, ama yalnızca siz açarsanız: `config.yaml` içinde
> `llm.providers` değerini `["gemini", "anthropic"]` yapın ve `ANTHROPIC_API_KEY`
> secret'ını ekleyin. O zaman Gemini bir videoyu yazamadığında (ör. günlük kota dolunca)
> senaryoyu Claude yazar ve bu ücretlidir (Claude Console'da, <https://platform.claude.com>,
> kredi yüklemek gerekir). Gemini anahtarı reddedilirse, Gemini bulunulan yerde
> kullanılamıyorsa veya hiç ücretsiz kota yoksa Claude devreye girmez. Kanalın ücretsiz
> kalmasını istiyorsanız ikisini de **yapmayın**. Claude'un ayarları `config.yaml` içindeki
> `llm.anthropic` bölümündedir. Yalnızca yerel denemelerde anahtar yerine `ant auth login`
> ile yapılan giriş de çalışır; GitHub Actions'ta çalışmaz.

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
Google Cloud projesi için faturalandırma gerekmez.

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

   | Secret              | Gerekli mi?                                        | Kaynak     |
   |---------------------|----------------------------------------------------|------------|
   | `GEMINI_API_KEY`    | Evet (ücretsiz)                                    | a) adımı   |
   | `PIXABAY_API_KEY`   | Önerilir (yoksa gradyan arka plan)                 | b) adımı   |
   | `PEXELS_API_KEY`    | İsteğe bağlı (yalnızca eski bir anahtarınız varsa) | c) adımı   |
   | `YT_CLIENT_ID`      | Evet                                               | d) adımı   |
   | `YT_CLIENT_SECRET`  | Evet                                               | d) adımı   |
   | `YT_REFRESH_TOKEN`  | Evet                                               | d) adımı   |
   | `ANTHROPIC_API_KEY` | Hayır; isteğe bağlı ve **ücretli**. Eklemezseniz kanal ücretsiz kalır | a) adımındaki not |

   GitHub CLI ile de eklenebilir: `gh secret set GEMINI_API_KEY` komutu değeri sorar,
   böylece değer kabuk geçmişine düşmez.

Ek notlar:

- Workflow, `data/history.json` dosyasını depoya geri yazmak için `contents: write` izni
  ister. Push 403 hatası verirse
  **Settings > Actions > General > Workflow permissions** ayarını
  **Read and write permissions** yapın.
- Workflow dosyası varsayılan dala (`main`) ulaştığı anda zamanlanmış çalıştırmalar
  devreye girer. Secret'lar eklenmeden başlayan bir çalıştırma, YouTube kimlik bilgileri
  ön kontrolünde **senaryo yazılmadan** hatayla durur. Bu zararsızdır.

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

export GEMINI_API_KEY=...       # ücretsiz: https://aistudio.google.com/apikey
export PIXABAY_API_KEY=...      # önerilir (yoksa gradyan arka plan)
export PEXELS_API_KEY=...       # isteğe bağlı, yalnızca eski bir anahtarınız varsa
# İsteğe bağlı ve ÜCRETLİ: ANTHROPIC_API_KEY (yalnızca config.yaml'da llm.providers'a "anthropic" eklenirse)
# Gerçek yükleme / YouTube kontrolü için ayrıca: YT_CLIENT_ID, YT_CLIENT_SECRET, YT_REFRESH_TOKEN

PYTHONPATH=src python -m ytauto check                     # kurulumu doğrula (YouTube: 1 kota birimi)
PYTHONPATH=src python -m ytauto check --skip-youtube      # YouTube API'sini çağırmadan
PYTHONPATH=src python -m ytauto check --skip-gemini       # Gemini API'sini çağırmadan
PYTHONPATH=src python -m ytauto run --format short --dry-run
PYTHONPATH=src python -m ytauto -v run --format auto      # -v: ayrıntılı günlük
PYTHONPATH=src python -m pytest -q                        # testler (tamamen çevrimdışı)
```

`pip install -e .` ile kurduysanız `PYTHONPATH=src python -m ytauto` yerine `ytauto`
yazabilirsiniz.

Bilgisayarınızda bir kez `ant auth login` ile Claude'a giriş yaptıysanız ve `config.yaml`
içinde `llm.providers` listesine `anthropic` eklediyseniz, yerel çalıştırmalarda Gemini
yazamadığında Claude (ücretli) devreye girebilir; `check` çıktısındaki `Claude` satırı bunu
gösterir. Varsayılan `["gemini"]` ile Claude hiç kullanılmaz.

Komutların davranışı:

- `run`
  - Sonucu (`RunResult`) JSON olarak stdout'a yazar; günlükler stderr'e gider.
  - `--format auto`, `config.yaml` içindeki `schedule` tablosundan şu anki UTC saate en yakın
    dilimi seçer ve seçimini ekrana yazar.
- `check`, kurulumu tek tek kontrol eder ve her satırı `[OK  ]`, `[WARN]`, `[FAIL]` veya
  `[SKIP]` olarak işaretler. Kontrol edilenler:
  - yapılandırma dosyası ve zamanlama;
  - senaryo yazarı:
    - `Gemini` satırı: `GEMINI_API_KEY` tanımlı mı (değilse `[FAIL]` ve ücretsiz anahtarın
      alınacağı adres; `llm.providers` listesinde `anthropic` varsa ve yalnızca Claude
      anahtarı tanımlıysa `[WARN]`, çünkü o zaman senaryoları ücretli Claude yazar);
    - `Claude` satırı: varsayılan ayarlarda
      `[SKIP] Claude: not used: not listed in llm.providers (...)`, yani Claude hiç
      kullanılmaz; `llm.providers` listesinde `anthropic` varsa ve anahtar yoksa
      `[SKIP] Claude: ANTHROPIC_API_KEY is not set (optional and paid; not needed)`; anahtar
      da varsa `[OK  ]` ve ücretli olduğu yazar;
    - `script writer` satırı: hangi yazarların hangi sırayla kullanılacağı, ör.
      `[OK  ] script writer: uses Gemini (free)`;
    - `Gemini API` satırı: Google'dan model listesi istenir (senaryo kotası harcanmaz).
      Anahtar çalışıyorsa `[OK  ] Gemini API: key works; models available: ...` yazar.
      `llm.gemini.models` içindeki bir model bu anahtara açık değilse `Gemini models`
      satırı onu ve açık olan modellerden örnekler gösterir. `--skip-gemini` bu isteği
      atlar;
  - stok görüntü anahtarları: Pixabay ve Pexels için birer satır (anahtar varsa `[OK  ]`,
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

**Kilitli videolar boşa üretilir.** Zamanlama çalışmaya devam eder ve her video yine
üretilir. Varsayılan ayarlarla bunun ücreti yoktur, ama Gemini'nin ücretsiz kotası ve depo
private ise GitHub Actions dakikaları harcanır; Claude'u açtıysanız (`llm.providers` içinde
`anthropic` ve `ANTHROPIC_API_KEY`) Claude'un yazdığı videolar da ücretlidir. Videoları ise
kimse göremez. Denetim sonuçlanana
kadar şunlardan birini yapın:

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
- Bu kota ücretsizdir ve faturalandırma eklemekle artmaz; daha fazla kota yalnızca yukarıdaki
  denetim formuyla istenebilir.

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

### 5. Ücretsiz kalması için

- AI Studio'da ve Google Cloud'da **faturalandırma (billing) eklemeyin**, "Upgrade" /
  "Set up billing" düğmelerine basmayın. Gemini'nin kotası dolarsa beklemek yeterlidir;
  sonraki çalıştırma kendiliğinden dener.
- Gemini anahtarını **yeni bir projede** oluşturun; faturalandırması açık bir projeyi
  seçmeyin.
- `config.yaml` içinde `llm.providers` listesine `anthropic` **eklemeyin** (varsayılan
  `["gemini"]`). Eski bir kurulumdan kalan `ANTHROPIC_API_KEY` secret'ını silin (sihirbaz
  bunu önerir).
- Repoyu **public** tutun veya private repoda GitHub'a ödeme yöntemi tanımlamayın.

Ayrıntılar "Maliyet" bölümündedir.

## Özelleştirme

Tüm ayarlar `config.yaml` dosyasındadır ve her ayarın yanında İngilizce/Türkçe açıklaması
vardır. Gizli anahtarlar bu dosyaya **yazılmaz**; her zaman ortam değişkenlerinden okunur.
Dosyayı GitHub'da düzenleyebilirsiniz (bkz. "Kurulumdan sonra").

- **Konu (niş):** `channel.niche`, `channel.audience`, `channel.style`. Örnek:
  `"mind-blowing science, space and history facts"`. Yapay zekâ tüm konuları bu alan içinden
  seçer ve geçmişteki son 60 konuyu tekrar etmez. `channel.niche` sihirbazın 7. adımında
  da değiştirilebilir.
- **Senaryo yazarı (yapay zekâ):**
  - `llm.providers`: yazarların deneme sırası (varsayılan `["gemini"]`: yalnızca ücretsiz
    Gemini). Ücretli Claude'u yedek olarak açmak için `["gemini", "anthropic"]` yazın ve
    `ANTHROPIC_API_KEY` secret'ını ekleyin; bir yazar yalnızca anahtar secret'ı tanımlıysa
    kullanılır. Claude; Gemini anahtarı reddedildiğinde, Gemini bulunulan yerde
    kullanılamadığında veya hiçbir modelin ücretsiz kotası olmadığında (`limit: 0`) devreye
    girmez, çünkü bunlar düzeltilmesi gereken sorunlardır.
  - `llm.gemini.models`: Gemini modelleri, deneme sırasıyla (varsayılan
    `["gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3.5-flash-lite"]`). Her modelin kendi
    ücretsiz günlük kotası vardır. Google bir modeli kaldırırsa onu listeden çıkarın veya
    yenisini yazın; `python -m ytauto check` bu anahtara açık modelleri gösterir.
  - `llm.gemini.max_output_tokens`: tek yanıt için üst sınır (düşünme + metin; varsayılan
    32768, 1024 ile 32768 arası). Google tek parça (akışsız) bir yanıtı en fazla 32768
    belirteçle sınırlar; daha büyük bir değer işe yaramaz.
  - `llm.anthropic.model`, `llm.anthropic.effort`, `llm.anthropic.max_tokens`: yalnızca
    isteğe bağlı, ücretli Claude için. `effort` değerini düşürmek (ör. `medium`) Claude
    maliyetini azaltır. Eski sürümlerdeki `llm.model`, `llm.effort` ve `llm.max_tokens`
    satırları hâlâ geçerlidir ve bu ayarlar olarak okunur (`llm.anthropic` içindeki değer
    önceliklidir).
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
  - Kota sınırı nedeniyle günde 6 yüklemeyi aşmayın (Kritik uyarı 2). Her video Gemini'nin
    günlük ücretsiz kotasından da en az 1 istek kullanır (bkz. "Maliyet").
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
| macOS/Linux: "yetkiniz yok" / "appropriate access privileges" / "Permission denied" | Dosyanın çalıştırma izni kaybolmuş (ör. ZIP başka bir programla çıkarıldı ya da repo eski bir sürümde Windows'tan GitHub'a yüklendi). Terminal'de `bash ` yazıp `kurulum.sh` dosyasını pencereye sürükleyin ve Enter'a basın; ya da proje klasöründe `chmod +x kurulum.sh KURULUM.command` çalıştırın. Sihirbaz bu iki dosyayı GitHub'a her zaman çalıştırılabilir olarak kaydeder; GitHub'daki repo sihirbazın bir sonraki yüklemesinde kendiliğinden düzelir. |
| macOS: "Homebrew ile şimdi kurayım mı?" sorusu yok, programlar eksik | Homebrew kurulu değil. <https://brew.sh> adresindeki tek satırlık komutu Terminal'de çalıştırın (ekrandaki "Next steps" komutlarıyla birlikte), sonra sihirbazı tekrar başlatın; ya da programları ekranda yazan adreslerden tek tek kurun. |
| Linux: "Python ortamı (.venv) oluşturulamadı" | Debian/Ubuntu'da `venv` modülü ayrı pakettir: `sudo apt install python3-venv` (sihirbaz sürüme özel paket adını da yazar). |
| "Paketler yüklenemedi" | Sihirbaz pip çıktısına göre nedeni yazar. "Dosya yolu Windows için çok uzun": proje klasörünü kısa bir yere taşıyın (aşağıdaki satır). "Diskte yer kalmamış": yer açın. "İnternet bağlantınızı kontrol edip tekrar deneyin": bağlantıyı kontrol edin; antivirüs, VPN veya kurumsal ağ indirmeleri engelliyor olabilir. "Bir dosyaya yazılamadı": açık kalan diğer kurulum pencerelerini kapatın. Başka bir hatada ekran görüntüsünü Claude'a gönderin. |
| Windows: "Proje klasörünün yolu Windows için çok uzun" | Windows'ta uzun dosya yolu desteği kapalı ve klasörün yolu, paketlerin kurulabilmesi için çok uzun (ör. OneDrive'daki Masaüstü). Dosya Gezgini'nde klasörü kesip `C:` sürücüsüne yapıştırın, adını `ytauto` yapın (`C:\ytauto`) ve oradaki `KURULUM.bat` dosyasına çift tıklayın. |
| "GitHub CLI (gh) sürümünüz çok eski" | Sihirbaz en az gh 2.36 ister. Windows: Komut İstemi'nde `winget upgrade -e --id GitHub.cli` (veya <https://cli.github.com> adresinden yeni sürümü kurun); macOS: `brew upgrade gh`; Linux: dağıtımın eski paketi yerine GitHub'ın resmî paket deposundan kurun (<https://github.com/cli/cli/blob/trunk/docs/install_linux.md>). Sonra sihirbazı tekrar çalıştırın. |
| "GH_TOKEN ortam değişkeni ayarlı" (veya `GITHUB_TOKEN`) | Bu değişken ayarlıyken GitHub CLI tarayıcıyla giriş yapmaz. Değişkeni kaldırıp sihirbazı tekrar çalıştırın. |
| "GitHub girişi tamamlanmadı" | Tarayıcıdaki onay yarım kaldı. Sihirbazı tekrar çalıştırıp kodu girin ve **Authorize github** deyin. |
| "'workflow' izni" hatası | Sihirbazı tekrar çalıştırın ve izin isteğini tarayıcıda onaylayın; olmazsa terminalde `gh auth refresh -s workflow` çalıştırıp sihirbazı tekrar başlatın. |
| "reposunda yönetici yetkiniz yok" veya "ana dalı 'main' değil" | O repo kullanılamaz. Sihirbaz başka bir repo adı sorar. |
| Eski kurulumunuz önerilmedi, "Güncellensin mi?" sorulmadı | Sihirbaz eski repoları açıklamalarından ("Otomatik YouTube kanalı (ytauto)") tanır. Açıklamayı değiştirdiyseniz "Repo adı" sorusuna eski reponun adını aynen yazın; sihirbaz onun bir ytauto reposu olduğunu görür ve "Güncellensin mi?" diye sorar. |
| "config.yaml GitHub'da değiştirilmiş" veya "config.yaml karşılaştırılamadı; GitHub'daki hâli olduğu gibi korundu." | Güncellemede ayarlarınız kaybolmasın diye GitHub'daki `config.yaml` olduğu gibi bırakıldı. Bu dosya yeni sürümle de çalışır (eski `llm.*` satırları yalnızca Claude ayarı sayılır, senaryoları Gemini yazar). Yeni sürümdeki yeni ayarları da isterseniz yeni klasördeki `config.yaml` ile GitHub'dakini karşılaştırıp GitHub'da düzenleyin. |
| "GitHub'daki dosyalar bu bilgisayardakilerle çakışıyor" | Aynı dosya (ör. `config.yaml`) hem GitHub'da hem bu bilgisayarda değiştirilmiş. Sihirbaz "GitHub'daki hâl kullanılsın mı?" diye sorar. `e` derseniz bu bilgisayardaki hâl `yedek-<tarih>` adlı bir yedek dala (branch) alınır, klasör GitHub'daki hâle getirilir ve sihirbaz devam eder; istediğiniz değişikliği sonra GitHub'da dosyayı düzenleyerek yapın. `h` (veya Enter) derseniz hiçbir şey değişmez ve sihirbaz durur; tekrar çalıştırınca aynı soru gelir. Yeni bir sürümü kurarken bu soruyla karşılaşıyorsanız yeni sürümü eski klasörün üzerine çıkarmışsınızdır: ayrı bir klasöre çıkarıp oradan başlatın (bkz. "Yeni sürümü kurmak"). |
| "Gemini anahtarı geçersiz" | Anahtarın tamamını AI Studio'daki kopyala simgesiyle yeniden kopyalayıp yapıştırın (baştan veya sondan bir parça eksik kalmış olabilir); olmazsa <https://aistudio.google.com/apikey> sayfasında yeni bir anahtar oluşturun. Proje adı veya numarası değil, anahtarın kendisi gerekir. |
| "Gemini anahtarları genellikle 'AIza' veya 'AQ.' ile başlar; yine de deneniyor." | Yapıştırdığınız değer bir Gemini anahtarına benzemiyor; sihirbaz yine de dener. Anahtar geçersiz çıkarsa AI Studio'da anahtarın kendisini kopyaladığınızdan emin olun. |
| "Anahtar doğru, ama Google bu hesaba ücretsiz kullanım hakkı vermiyor" (`limit: 0`) | Anahtar çalışıyor ama Google bu hesaba veya projeye ücretsiz kota tanımamış. AI Studio'da anahtar oluştururken **yeni bir proje** seçip yeni bir anahtar alın; olmazsa başka bir Google hesabıyla deneyin. **Faturalandırma (billing) eklemeyin**: o zaman kullanım ücretli olur. "Anahtar yine de kaydedilsin mi?" sorusunda Enter = hayır; ücretsiz kullanım açılmadan videolar yazılamaz. |
| "Google, Gemini API'yi şu an bağlandığınız yerden kullandırmıyor" | Google bulunduğunuz yerden (veya VPN/proxy'nizin yerinden) Gemini'yi kullandırmıyor ("User location is not supported"). VPN veya proxy açıksa kapatıp tekrar deneyin. Videolar GitHub'ın sunucularında yazıldığı için anahtar orada çalışabilir: "Anahtar yine de kaydedilsin mi?" sorusuna Enter (evet) deyin ve deneme videosunun sonucuna bakın. |
| "Anahtar doğrulanamadı. Yine de kaydedilsin mi?" | Google'a ulaşılamadı (internet, antivirüs veya kurumsal ağ). Enter (hayır) deyip bağlantınızı kontrol edin ve anahtarı tekrar yapıştırın. |
| "Yalnızca N karakter alındı" ya da yapıştırınca hiçbir şey görünmüyor | Yapıştırma çalışmadı. Farenin sağ tuşuyla yapıştırmayı deneyin ya da anahtarı tarayıcıda yeniden kopyalayıp sihirbazda **yalnızca Enter**'a basın; sihirbaz anahtarı panodan alır ("Panodaki bu anahtar kullanılsın mı?" sorusuna Enter). macOS ve Linux'ta yapıştırdığınız ekranda hiç görünmeyebilir; bu normaldir, Enter'a basınca sihirbaz kaç karakter aldığını yazar. |
| "Anahtar girilmedi (panoda da bu türde bir anahtar yok)." | Enter'a bastınız ama panoda bu türde bir anahtar yok. Anahtarı sayfadaki kopyala simgesiyle yeniden kopyalayın. Gemini anahtarı zorunlu olduğu için sihirbaz tekrar sorar. |
| "Ücretli Claude anahtarı GitHub'dan silinsin mi?" | Eski bir kurulumdan kalan Claude anahtarı. Senaryoları artık ücretsiz Gemini yazar; Enter (evet) deyin. Silinemezse sihirbaz, `ANTHROPIC_API_KEY` satırındaki çöp kutusu simgesiyle elle silebileceğiniz sayfayı yazar. Silmeseniz de `config.yaml` içinde `llm.providers` listesinde `anthropic` yoksa kullanılmaz. |
| "MALİYET: Ücret çıkabilir" | `ANTHROPIC_API_KEY` GitHub'da duruyor ve `config.yaml` içinde `llm.providers` listesinde `anthropic` var: Gemini yazamadığında senaryoyu ücretli Claude yazar. Sihirbazı tekrar çalıştırıp anahtarın silinmesine evet deyin veya `llm.providers` değerini `["gemini"]` yapın. |
| "Deneme videosu üretildi ama senaryosunu Gemini değil, ÜCRETLİ Claude yazdı" | Gemini çalışmadı. İndirilen klasördeki `run.log` dosyasında "Gemini" geçen satırlar nedenini söyler (ör. anahtar reddedildi, kota yok). Sihirbazı tekrar çalıştırıp Gemini anahtarını değiştirin ve ücretli Claude anahtarını silin. |
| "Bu, başka bir hizmetin anahtarı (ör. Gemini anahtarı)" | Pixabay veya Pexels sorusuna başka bir hizmetin anahtarını yapıştırdınız; anahtar gönderilmedi. Doğru sitenin anahtarını kopyalayın. |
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

Hata mesajları İngilizcedir. Çalıştırmanın günlüğünde ("Make and upload the video" adımı)
veya artifact içindeki `run.log` dosyasında görünür.

| Belirti | Neden / Çözüm |
|---|---|
| "No API key for writing the scripts is set" | `GEMINI_API_KEY` secret'ı yok veya adı yanlış yazılmış. Sihirbazı tekrar çalıştırarak ekleyin (4. adım) ya da **Settings > Secrets and variables > Actions** bölümünde `GEMINI_API_KEY` adıyla ekleyin. |
| "Google rejected the Gemini API key" veya "contains characters that cannot be part of a key" | Anahtar silinmiş, yanlış, geçersiz ya da yanına başka bir harf veya işaret kopyalanmış. <https://aistudio.google.com/apikey> adresinde yeni bir ücretsiz anahtar oluşturun; sihirbazı tekrar çalıştırıp "GEMINI_API_KEY zaten kayıtlı." sonrasındaki "Değiştirmek ister misiniz?" sorusuna `e` deyin. Faturalandırma eklemeyin. |
| "Gemini's free daily quota is used up for every configured model" | Normaldir, hiçbir şey bozulmadı ve **ücret çıkmaz**: Gemini modellerinin bugünkü ücretsiz kotası doldu ve bu saatin videosu atlandı. Kota Türkiye saatiyle 11:00'de (ABD yaz saatinde 10:00) yenilenir; sonraki zamanlanmış çalıştırma kendiliğinden dener. Sık oluyorsa zamanlamadaki video sayısını azaltın (bkz. "Özelleştirme") ve AI Studio'da sınırlarınıza bakın. Mesajda bazı modeller için "no free quota at all ('limit: 0')" yazıyorsa o modellerin bu hesapta hiç ücretsiz kotası yoktur; onları `llm.gemini.models` listesinden çıkarabilirsiniz. **Faturalandırma eklemeyin.** |
| "Google gives this Gemini key no free quota for any configured model" (`limit: 0`) | Bu, günlük kotanın dolması **değildir**; beklemek düzeltmez. Google bu anahtarın projesine (veya hesabına) hiçbir model için ücretsiz Gemini kullanımı vermiyor. <https://aistudio.google.com/apikey> adresinde **yeni bir projede** (veya başka bir Google hesabıyla) yeni bir anahtar oluşturun; sihirbazı tekrar çalıştırıp "GEMINI_API_KEY zaten kayıtlı." sonrasındaki "Değiştirmek ister misiniz?" sorusuna `e` deyin. **Faturalandırma eklemeyin.** |
| "Google refused the Gemini request" (`FAILED_PRECONDITION`, ör. "User location is not supported") | Google, isteğin geldiği yerden (GitHub'ın o anki sunucusu) Gemini'yi kullandırmadı. Genellikle geçicidir; sonraki çalıştırma başka bir sunucuda olabilir. Sürekli oluyorsa ekran görüntüsünü Claude'a gönderin. Faturalandırma eklemek bunu çözmez. |
| "No Gemini model could write the script" | Mesajda her model için neden yazar:<br>- "model not found": model kaldırılmış veya adı yanlış; `config.yaml` içindeki `llm.gemini.models` listesini düzeltin (`python -m ytauto check` bu anahtara açık modelleri gösterir).<br>- "server error", "no answer within" veya "could not reach the Gemini API": Google geçici olarak yoğun ya da bağlantı kesildi; sonraki çalıştırma tekrar dener.<br>- "still rate limited": dakikalık sınır birkaç beklemeden sonra da sürdü; geçicidir. Sık oluyorsa zamanlamadaki video sayısını azaltın.<br>- "quota or capacity exhausted": Google o modeli şu an kullandırmıyor (kapasite dolu); geçicidir. Mesajda "spending cap" geçiyorsa projede faturalandırma açıktır: anahtarı yeni bir projede oluşturun.<br>- "request rejected": Google isteği reddetti; mesajdaki nedeni okuyun. Sürekli oluyorsa model adını kontrol edin veya ekran görüntüsünü Claude'a gönderin.<br>- "the answer was blocked": Google'ın güvenlik filtresi yanıtı durdurdu (ytauto bir kez daha dener). Sürekli oluyorsa `channel.niche` konusunu daha zararsız bir konuya çevirin.<br>- "the answer was cut off": yanıt `llm.gemini.max_output_tokens` sınırına ulaştı. Bu değer zaten en fazla 32768 olabilir; `long.target_words` değerini düşürün veya o modeli `llm.gemini.models` listesinde aşağı alın. |
| "Gemini did not finish the script within 25 minutes" | Google'ın sunucuları çok yavaş yanıt verdi veya yoğundu; ytauto bir senaryo isteği için en fazla 25 dakika bekler (bütün modeller ve yeniden denemeler dahil). Bir şey bozulmadı; sonraki zamanlanmış çalıştırma tekrar dener. |
| "Every script writer failed" | Hem Gemini hem (Claude'u açtığınız için) Claude yazamadı; mesajda ikisinin nedeni de yazar. |
| Anthropic'ten ücret geliyor, "Paid script" uyarısı veya günlükte "This answer was written by Claude" | `config.yaml` içinde `llm.providers` listesinde `anthropic` var ve `ANTHROPIC_API_KEY` secret'ı tanımlı; Gemini yazamadığında Claude devreye girer ve bu ücretlidir. `llm.providers` değerini `["gemini"]` yapın ve secret'ı silin (**Settings > Secrets and variables > Actions**). |
| `invalid_grant` / "Google rejected the YouTube refresh token" | Consent screen hâlâ **Testing** durumunda (7 gün kuralı), Google şifreniz değişti veya erişim kaldırıldı. Uygulamayı **In production** yapın, sonra **sihirbazı tekrar çalıştırın** ve "YouTube izni zaten kayıtlı. Yenilemek ister misiniz?" sorusuna `e` deyin (bkz. "Sihirbazı tekrar çalıştırmak"). Elle kurulumda: `scripts/get_refresh_token.py` ile yeni token alın ve `YT_REFRESH_TOKEN` secret'ını güncelleyin. |
| Videolar hep **private** ve görünürlükleri değiştirilemiyor | Kritik uyarı 1: proje denetimden geçmemiş, bu kilit YouTube Studio'dan kaldırılamaz. Denetim başvurusu yapın (haftalar sürebilir, reddedilebilir); o zamana kadar yayınlamak istediğiniz videoyu Studio'dan indirip kendiniz yeniden yükleyin. Kilitli videolar boşa üretilir (Gemini kotası, private repoda Actions dakikaları): istemezseniz **Actions > YouTube video > "..." > Disable workflow** ile otomasyonu durdurun. |
| `quotaExceeded` | Günlük 10.000 birim doldu; gece yarısı (Pasifik saati) sıfırlanır. Zamanlamadaki yükleme sayısını azaltın. Daha fazla kota yalnızca "YouTube API Services - Audit and Quota Extension" formu (<https://support.google.com/youtube/contact/yt_api_form>) ile istenebilir; Google Cloud Console'daki kota sayfası YouTube Data API kotasını artırmaz. |
| `uploadLimitExceeded` | Kanalın günlük yükleme limiti doldu. 24 saat bekleyin; kanalı telefonla doğrulayın. |
| Küçük resim uyarısı ("Custom thumbnails need a verified channel") | Kanalı <https://www.youtube.com/verify> adresinden doğrulayın. Video yine de yayında kalır. |
| "narration is still too long" (Shorts) | Hız artırma ve kısaltma isteğine rağmen metin 58 sn'yi aştı. `short.target_words` değerini düşürün (ör. 110) veya `tts.rate` değerini artırın. |
| edge-tts hataları ("edge-tts failed for scene", 403, `WSServerHandshakeError`, `NoAudioReceived`, bağlantı hataları) | Microsoft'un resmî olmayan servisi geçici olarak erişilemiyor veya değişmiş. ytauto her sahneyi birkaç kez dener. edge-tts'in 7.3.0'dan eski sürümleri Ekim 2026'dan beri çalışmıyor; ytauto **7.4.2 veya daha yeni** bir sürümünü kullanır. Workflow her çalıştırmada en yeni sürümü kendisi kurar: kurulan sürüm "Install Python packages" adımının günlüğünde yazar. Microsoft bir değişiklik yaptığında yeni bir edge-tts sürümü genellikle birkaç gün içinde çıkar ve sonraki çalıştırmalar onu kendiliğinden alır; beklemek çoğu zaman yeterlidir. Sorun sürerse başka bir `tts.voice` deneyin. Yeni sürüm 8.x olursa `requirements.txt` içindeki `edge-tts>=7.4.2,<8` aralığını genişletmek gerekir. Yerelde: `pip install -U edge-tts`. |
| Altyazıda bazı kelimeler sesten biraz önce veya sonra vurgulanıyor | edge-tts bazen bazı kelimelerin zamanlamasını göndermez (bilinen bir edge-tts hatası). ytauto bu kelimelerin zamanını komşu kelimelerden tahmin eder; altyazıda yine bütün kelimeler bulunur. `run.log` içinde "their timings were interpolated" satırları bunu gösterir. Zararsızdır. |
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
okuyabilir: `status`, `run_id`, `format`, `dry_run`, `title`, `url`, `video_id`,
`script_writer` (senaryoyu yazan, ör. `Gemini (gemini-4-hydrogen), free`) ve `script_paid`
(`true` ise senaryoyu ücretli Claude yazmıştır).

## Geliştirme

- Kod `src/ytauto/` altındadır. Modüller arasındaki sözleşme `SPEC.md` dosyasında anlatılır.
  Paylaşılan veri tipleri `models.py`, yapılandırma `config.py` içindedir. Senaryo yazarları:
  `llm.py` (ortak kısım, istemler, doğrulama ve isteğe bağlı Claude), `gemini.py` (Gemini
  REST API'si; SDK kullanmaz, anahtar yalnızca `x-goog-api-key` başlığında gider) ve
  `llm_base.py` (ortak arayüz ve hata türleri).
- Kurulum sihirbazı `scripts/kurulum.py` dosyasıdır (Python 3.10+). `KURULUM.bat`
  (Windows), `KURULUM.command` (macOS) ve `kurulum.sh` (Linux/macOS) yalnızca gerekli
  programları bulup sihirbazı başlatır. `.gitattributes`, bu dosyaların satır sonlarını
  sabitler (`.bat` için CRLF, diğerleri için LF); `kurulum.sh` ve `KURULUM.command` git'te
  çalıştırılabilir (`100755`) olarak tutulur. `scripts/get_refresh_token.py`, elle
  kurulumdaki YouTube token betiğidir; sihirbaz da onun izin listesini ve JSON kontrolünü
  kullanır.
- Testler tamamen çevrimdışıdır. Gemini (`tests/gemini_fakes.py`: Google'ın hata
  biçimindeki gerçekçi yanıtlarla sahte bir oturum), Claude, edge-tts, Pixabay, Pexels ve
  YouTube taklit (mock) edilir; ffmpeg ile video oluşturma ise gerçekten test edilir.
  Sihirbazın testleri (`tests/test_kurulum.py`) sahte bir `gh` programı ve "GitHub" yerine
  yerel git depolarıyla çalışır:

  ```bash
  PYTHONPATH=src python -m pytest -q
  ```

- `.github/workflows/tests.yml` testleri her push ve pull request'te Python 3.11, 3.12 ve
  3.13 ile çalıştırır.
