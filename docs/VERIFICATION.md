# التحقق من الافتراضات (Verification checklist)

**تم التحقق في 2026-12-07 (وضع الزائر):** `AllSupplierTendersForVisitorAsync` بنفس المعاملات، والغلاف `data` و`totalCount` و`pageSize` و`currentPage`، وحقول `tenderName` و`agencyName` و`referenceNumber` و`tenderStatusId` و`submitionDate` و`lastOfferPresentationDate` و`tenderActivityName` و`isUGRP`، والبحث من الخادم بـ`MultipleSearch` و`TenderNumber`، وصفحة التفاصيل `DetailsForVisitor?STenderId=<tenderIdString>`. صفحة الدخول محمية بـCloudflare Turnstile.

الجدول التالي يخص وضع المورد (session) الذي ما زال غير مؤكد.

كل بند هنا مرتبط بمفتاح في `config/settings.json`. شغّل `discover` و`capture` ثم املأ عمود النتيجة وحدّث الإعدادات.

| # | السؤال | أين يظهر الجواب | المفتاح في الإعدادات | الحالة |
|---|---|---|---|---|
| 1 | ما الحقل الذي يحمل عنوان المنافسة في JSON القائمة؟ | `data/raw/*/listing_page_1_fields.json` | `field_map.tender_name` | افتراض |
| 2 | حقول الجهة، تاريخ النشر، آخر موعد للعروض، الرقم المرجعي، النشاط | نفس الملف | `field_map.*` | افتراض |
| 3 | غلاف الـJSON (array أم object) ومفاتيح العدد الكلي | `top_level_keys` في ملف الحقول | `listing.envelope_keys`, `total_count_keys`, `page_count_keys` | افتراض |
| 4 | معاملات كل View Component (الاسم، GET/POST) | `capture` ثم `network_log.json` | `details.components.*.params` | افتراض (`tenderIdStr`) |
| 5 | شكل رابط المرفق والطلب الفعلي عند الضغط | `capture` (اضغط على مرفق) | `attachments.*` | افتراض |
| 6 | قيم `PublishDateId` ومعانيها | `capture` مع تغيير فلتر التاريخ | `listing.publish_date_id` | جزئي (5 مرصودة) |
| 7 | هل يوجد معامل بحث بالاسم؟ | `capture` مع استخدام مربع البحث | `listing.search_param` | غير معروف، البحث محلي حاليًا |
| 8 | الـheaders المطلوبة (`X-Requested-With`, `RequestVerificationToken`, `Referer`) | `request_headers` في `network_log.json` | `headers`, `listing.referer_path`, `details.referer_path` | افتراض |
| 9 | cookies الجلسة ومدتها | Application tab (الأسماء فقط) | — | غير معروف |
| 10 | ماذا يعيد الخادم عند انتهاء الجلسة | شغّل `discover` بعد انتهاء الجلسة | `http.check_response` | مغطى: 401/302/HTML |
| 11 | أقصى `PageSize` | جرّب بحذر قيمة أكبر | `listing.page_size` | 6 مرصودة |
| 12 | هل الترتيب الأحدث أولًا؟ | قارن صفحتين | `listing.sorted_newest_first` | غير معروف (false) |
| 14 | هل التنزيل يتطلب شراء الكراسة أو موافقة؟ | `capture` | المرفقات تُعلّم `needs_manual_action` إذا رجع HTML | غير معروف |
| 16 | rate limits | راقب 429 | `limits.*` | قيم محافظة |

## الإجراء

1. `python -m etimad_monitor login`
2. `python -m etimad_monitor discover --tender-name "<اسم منافسة تعرفها>"`
3. `python -m etimad_monitor capture` ثم افتح نفس المنافسة واضغط على تبويب المرفقات وعلى مرفق.
4. راجع `data/raw/` وتأكد أنه لا توجد بيانات حساسة قبل مشاركة أي ملف.
5. حدّث `config/settings.json` (أو `config/settings.local.json` المستثنى من git) وغيّر `verified` إلى `true` لكل قسم تم التحقق منه.
6. `python -m etimad_monitor run --tender-name "<نفس الاسم>" --export` وتحقق من النتيجة يدويًا.
