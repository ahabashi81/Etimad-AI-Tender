# Etimad AI Tender Monitoring

أداة Python لمراقبة منافسات منصة **اعتماد** (tenders.etimad.sa) من حساب المورد، وفلترة منافسات الذكاء الاصطناعي والبيانات بكلمات مفتاحية عربية وإنجليزية، ثم جلب تفاصيل المنافسات المطابقة وتنزيل مرفقاتها وحفظ كل شيء في SQLite وتصديره إلى CSV/Excel.

> **وضع الزائر (الافتراضي، بدون تسجيل دخول):** صفحة دخول اعتماد محمية بـCloudflare Turnstile، وهذه الحماية ترفض أي متصفح آلي، لذلك لا يحدث شيء بعد إدخال رقم الهوية من نافذة Playwright. الأداة لا تتجاوز هذه الحماية. بدلًا من ذلك تستخدم الواجهات العامة لاعتماد التي يراها أي زائر: `AllSupplierTendersForVisitorAsync` للقائمة، والبحث بالاسم عبر `MultipleSearch`، وصفحة `DetailsForVisitor` للتفاصيل. تم التحقق من هذه الواجهات وحقولها في 2026-12-07. تنزيل المرفقات يحتاج حساب مورد (`"auth_mode": "session"`)، ولذلك يتوقف في وضع الزائر.
>
> **تنبيه مهم:** أسماء المعاملات وحقول الـJSON لم يتم التحقق منها كلها بعد. كل جزء غير مؤكد معزول في `config/settings.json` ومعلّم بـ`"verified": false`. ابدأ دائمًا بـ`discover` (انظر [docs/VERIFICATION.md](docs/VERIFICATION.md)) قبل الاعتماد على النتائج.

## ما الذي يفعله

| المرحلة | الوحدة | الحالة |
|---|---|---|
| دخول يدوي (CAPTCHA/MFA يحلها المستخدم) وحفظ `storage_state` | `session.py` | جاهز |
| جلب القائمة `AllSupplierTendersAsync` مع pagination | `client.py`, `parser.py` | جاهز، المعاملات من الإعدادات |
| فلترة عربي/إنجليزي من `config/keywords.json` | `keyword_filter.py`, `normalize.py` | جاهز ومختبر |
| تفاصيل `Get*ViewComponent` | `details.py` | جاهز، أسماء المعاملات **افتراض** |
| بحث مباشر في اعتماد بالفلاتر وحفظ المختار فقط | `live_search.py`, `web/app.py` | جاهز، المعاملات متحقق منها |
| تنزيل المرفقات عبر نفس جلسة المتصفح | `attachments.py` | جاهز، شكل الروابط **افتراض** |
| SQLite: `tenders`, `tender_details`, `attachments`, `monitoring_logs`, `runs` | `database.py` | جاهز |
| تصدير CSV / Excel | `exporter.py` | جاهز |
| وضع الاكتشاف (dump خام مع حجب الأسرار) | `discovery.py` | جاهز |
| اختبار منافسة واحدة بالاسم `--tender-name` | كل المراحل | جاهز |

## التثبيت (Windows / PowerShell)

```powershell
cd C:\dev\Etimad-AI-Tender
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e ".[dev]"
python -m playwright install chromium
```

لاستخدام Chrome أو Edge المثبت بدل Chromium ضع `"channel": "chrome"` أو `"msedge"` في قسم `browser` في الإعدادات.

## واجهة الويب

**بحث في اعتماد (الصفحة الرئيسية):** يبحث مباشرة في منصة اعتماد بالفلاتر التي تختارها، ولا يحفظ شيئًا: كلمات البحث، رقم المنافسة، الرقم المرجعي، الجهة الحكومية، النشاط الرئيسي، نوع المنافسة، منطقة التنفيذ، حالة المنافسة (الافتراضي: النشطة)، قيمة وثائق المنافسة، تاريخ النشر، ونطاق آخر موعد للعروض. حدّد المنافسات التي تريدها ثم اضغط «حفظ المحدد»، واختر «مع صفحة التفاصيل» إن أردت حفظ صفحة التفاصيل العامة أيضًا. أسماء معاملات البحث تم التحقق منها من نموذج البحث في صفحة الزوار (`live_search` في `config/settings.json`). كل طلب بحث هو طلب واحد إلى اعتماد، مع فاصل 2 إلى 4 ثوانٍ بين الطلبات، وقوائم الجهات والأنشطة تُحفظ مؤقتًا في `data/lookups.json` لمدة 24 ساعة.

**صفحة «المنافسات»:** فيها قائمتان. «منافسات الذكاء الاصطناعي» تُبنى في الخلفية: يقرأ البرنامج كل المنافسات النشطة للمدة المختارة (الافتراضي أسبوع)، ويبحث في اعتماد بالكلمات المعلَّمة 🔍، ثم يقرأ صفحة تفاصيل كل منافسة مرشحة ويبقيها فقط إن ظهرت كلمة من «تصنيفات الذكاء الاصطناعي» في اسمها أو «الغرض من المنافسة». أول فحص يأخذ 4 دقائق تقريبًا للأسبوع (طلب كل 6 ثوانٍ، لأن اعتماد ردّت 429 على الطلبات الأسرع)، والنتيجة تُحفظ 30 دقيقة وتفاصيل كل منافسة يومًا كاملًا. «جميع المنافسات النشطة» تُعرض صفحة صفحة من اعتماد، وتُحمَّل تفاصيل كل بطاقة (الغرض، الضمان الابتدائي وعنوانه، الضمان النهائي) واحدة تلو الأخرى. زر «بحث» يفتح الفلاتر ويغيّر المدة. زر «إضافة إلى CRM» غير مربوط بعد: الكود في `crm_send` داخل `etimad_monitor/web/app.py`.

**تصنيفات الذكاء الاصطناعي:** الافتراضية في `config/ai_taxonomy.json`، وتعديلاتك من الصفحة تُحفظ في `data/ai_taxonomy.json`.

**الغرض من المنافسة:** قائمة اعتماد لا ترسل «الغرض من المنافسة»، فهو في صفحة التفاصيل العامة فقط. لذلك في كل بطاقة زر «عرض الغرض من المنافسة» (طلب واحد للمنافسة، ويُخزَّن)، وزر «عرض الغرض للكل» يجلبه لنتائج الصفحة واحدة تلو الأخرى بتمهّل. الحفظ مع «صفحة التفاصيل» يخزّن الغرض والاسم الكامل، ويمكن البحث في «المحفوظة» بنص الغرض. منافسات المنصة الخارجية ليس لها صفحة تفاصيل للزوار، واعتماد يرسل اسمها مختصرًا.

**المحفوظة:** تعرض فقط المنافسات التي حفظتها، مع فلاتر محلية وزر «إزالة من المحفوظة». أمر `sync` في سطر الأوامر ما زال موجودًا لمن يريد الجلب الجماعي، لكنه لم يعد في الواجهة، والمنافسات التي يجلبها لا تظهر في «المحفوظة».

```powershell
docker compose up -d --build web
```

ثم افتح http://localhost:3900. الواجهة متاحة على جهازك فقط (127.0.0.1) لأنها تشغّل الطلبات بجلستك في اعتماد. منها تستطيع:

- رؤية حالة الجلسة والإعدادات غير المؤكدة وإحصائيات المنافسات والمرفقات
- تشغيل منافسة واحدة بالاسم أو الرقم، أو دورة مراقبة كاملة، أو فحص البيانات (discover)، ومتابعة السجل مباشرة
- البحث في المنافسات بالاسم وفتح تفاصيل أي منافسة: البيانات، الكلمات المطابقة، نص التفاصيل، وتنزيل المرفقات
- تصدير Excel لكل المنافسات أو لمنافسة واحدة، وتجربة الكلمات المفتاحية على أي نص
- واجهة الـAPI موثقة في http://localhost:3900/api/docs

تسجيل الدخول نفسه يبقى من جهازك (انظر الخطوة التالية)، ثم حدّث الصفحة.

## التشغيل عبر Docker

الصورة مبنية على صورة Playwright الرسمية (تعمل على arm64 وamd64) وفيها Chromium جاهز. لا تحتاج منافذ (ports) لأنها أداة CLI. كل البيانات في volumes على جهازك: `data/` و`downloads/` و`exports/` و`logs/` و`.session/`.

```powershell
docker compose build
```

أمر `login` وأمر `capture` يحتاجان نافذة متصفح ظاهرة، لذلك يعملان على الجهاز نفسه وليس داخل الحاوية. استخدم Edge المثبت حتى لا تحتاج تنزيل Chromium:

```powershell
python -m venv .venv; .\.venv\Scripts\python -m pip install -e .
```
```powershell
.\.venv\Scripts\python -m etimad_monitor --browser-channel msedge login
```

الجلسة تُحفظ في `.session/` وتقرأها الحاوية تلقائيًا. بعدها كل شيء داخل Docker:

```powershell
docker compose run --rm etimad discover --tender-name "اسم المنافسة"
```
```powershell
docker compose run --rm etimad run --tender-name "اسم المنافسة" --export
```
```powershell
docker compose run --rm etimad export --all
```
```powershell
docker compose run --rm --entrypoint pytest etimad
```

## الاستخدام

### 1. تسجيل الدخول (مرة لكل جلسة)

```powershell
python -m etimad_monitor login
```

تفتح نافذة متصفح على صفحة دخول اعتماد. أدخل بياناتك وحل CAPTCHA وMFA بنفسك، وبعد ظهور صفحة المنافسات اضغط Enter في الطرفية. البرنامج لا يقرأ ولا يحفظ اسم المستخدم أو كلمة المرور، ويحفظ فقط الجلسة في `.session/storage_state.json` (مستثنى من git).

### 2. الاكتشاف والتحقق (قبل أي تشغيل حقيقي)

```powershell
python -m etimad_monitor discover
python -m etimad_monitor discover --tender-name "اسم المنافسة"
python -m etimad_monitor capture
```

- `discover` يطلب صفحة واحدة من القائمة وكل الـView Components لمنافسة واحدة، ويحفظ الردود في `data/raw/<timestamp>/` بعد حجب الـcookies والـtokens. الملف `listing_page_1_fields.json` يعرض أسماء الحقول الحقيقية وأنواعها.
- `capture` يفتح متصفحًا بالجلسة المحفوظة ويسجل كل طلبات `*.etimad.sa` أثناء تصفحك اليدوي (افتح منافسة واضغط على مرفق). هذا يكشف طلب التنزيل الحقيقي.

بعدها حدّث `field_map` و`listing` و`details.components` في الإعدادات وغيّر `verified` إلى `true`.

### 3. اختبار منافسة واحدة بالاسم

```powershell
python -m etimad_monitor run --tender-name "منصة الذكاء الاصطناعي" --export
python -m etimad_monitor run --tender-name "اسم المنافسة الكامل" --name-match exact
python -m etimad_monitor run --tender-id 123456 --no-download
```

اسم المنافسة يمر عبر كل المراحل:

1. **القائمة:** إذا كان `listing.search_param` مضبوطًا (بعد التحقق من معامل البحث) يُرسل الاسم للخادم. غير ذلك (الوضع الحالي) يتم البحث محليًا في الصفحات حتى `single_tender_max_pages`، ويتوقف عند أول صفحة فيها تطابق.
2. **المطابقة:** المقارنة بعد توحيد النص العربي (الهمزات، ة/ه، ى/ي، التشكيل). `contains` افتراضيًا، أو `exact`. إذا لم يوجد حقل عنوان في القائمة، اضبط `details.filter_source` على `detail_minimal` ليبحث في نص الـcomponent، أو استخدم `--tender-id`.
3. **التفاصيل والمرفقات:** تُجلب دائمًا للمنافسة المستهدفة.
4. **قاعدة البيانات:** `tender_name` محفوظ في `tenders` و`tender_details` و`attachments` و`monitoring_logs`، و`runs.target` يسجل الاسم المطلوب.
5. **التصدير:** `export --tender-name` يصدّر هذه المنافسة ومرفقاتها فقط. المرفقات تُحفظ في `downloads/<tender_id>_<اسم-المنافسة>/`.

يمكن أيضًا وضع الاسم في `config/settings.json` تحت `"tender_name"`، والـCLI يتغلب عليه.

### 4. دورة مراقبة عادية

```powershell
python -m etimad_monitor run --export
```

### 5. أدوات أخرى

```powershell
python -m etimad_monitor export --all --format xlsx
python -m etimad_monitor check-keywords "توريد منصة الذكاء الاصطناعي"
```

رموز الخروج: `0` نجاح، `2` توقف (انتهاء جلسة، 403/429، CAPTCHA)، `3` المنافسة المطلوبة غير موجودة.

## الكلمات المفتاحية

`config/keywords.json`: لكل كلمة `term` و`weight` و`match` (`word` أو `substring`) و`category` و`exclude` اختيارية. المنافسة تُعتبر مطابقة إذا كان مجموع الأوزان ≥ `min_score`.

- العربية: إزالة التشكيل والتطويل، توحيد أ/إ/آ إلى ا، ة إلى ه، ى إلى ي، مع السماح بالسوابق (ال، و، ب، لل...).
- الإنجليزية: مطابقة بحدود الكلمة، لذلك `AI` لا تطابق "maintenance" و`RAG` لا تطابق "storage".

## الأمان والامتثال

- لا تجاوز لـCAPTCHA أو MFA أو أي حماية. الدخول يدوي دائمًا.
- لا تغيير لـUser-Agent ولا proxies.
- طلبات بطيئة ومحدودة: تأخير عشوائي 3 إلى 6 ثوانٍ، وسقف للصفحات والتفاصيل والتنزيلات لكل دورة (`limits`).
- توقف فوري بلا إعادة محاولة عند 401 أو 403 أو 429 أو التحويل لصفحة الدخول أو ظهور CAPTCHA أو HTML بدل JSON.
- الـcookies والـtokens والبريد والجوال تُحجب في السجلات وملفات الاكتشاف (`redact.py`).
- الجلسة لا تُرسل لأي نطاق خارج `*.etimad.sa`. روابط المرفقات الخارجية تُسجل كـ`blocked_host`، ومنافسات UGR تُعلّم للمراجعة اليدوية.
- `data/`، `downloads/`، `exports/`، `logs/`، `.session/` كلها في `.gitignore`.
- **قبل الجدولة:** راجع شروط استخدام منصة اعتماد وتأكد أن الجمع الآلي مسموح لحسابك. القدرة على التصفح اليدوي لا تعني الإذن بالأتمتة.

## الاختبارات

```powershell
pytest
```

الاختبارات تعمل بلا إنترنت وبلا دخول، على transport وهمي وبيانات اصطناعية في `tests/fixtures/` (ليست ردودًا حقيقية من اعتماد). بعد `discover` يُفضل إضافة عينات حقيقية بعد حذف أي بيانات حساسة.

## هيكل المشروع

```
config/            settings.json, keywords.json
etimad_monitor/
  cli.py           login | discover | capture | run | export | check-keywords
  session.py       دخول يدوي + BrowserContext من storage_state
  http.py          Requester (Playwright), شروط التوقف, RateLimiter
  client.py        القائمة, View Components, التنزيل, retries
  parser.py        JSON/HTML -> نماذج (بدون شبكة)
  normalize.py     توحيد النص العربي
  keyword_filter.py, classifier.py, tender_name.py
  details.py, attachments.py, database.py, exporter.py, discovery.py, pipeline.py
docs/              ROADMAP.md, VERIFICATION.md
tests/
```

انظر [docs/ROADMAP.md](docs/ROADMAP.md) للمراحل القادمة.
