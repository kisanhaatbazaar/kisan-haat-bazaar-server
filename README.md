# किसान हाट बजार — सर्भर (Backend)

सबै प्रयोगकर्ताले एउटै विज्ञापन देख्ने साझा सर्भर। Python मात्र चाहिन्छ,
अरू केही install गर्नु पर्दैन (standard library + SQLite)।

Shared backend so every user sees the same listings. Python 3 standard
library only, SQLite storage, no external dependencies.

## API

| Method | बाटो (Path) | काम |
|---|---|---|
| GET | `/health` | सर्भर चलिरहेको छ कि छैन |
| GET | `/privacy` | गोपनीयता नीति पेज (नेपाली) — Play Store का लागि यही लिङ्क |
| GET | `/api/listings?q=&category=&district=&type=sell\|buy&limit=&offset=` | विज्ञापन सूची, खोज/छान्ने सहित |
| POST | `/api/listings` | नयाँ विज्ञापन (फोटो `photoBase64` मा, २ MB सम्म JPG/PNG/WebP) |
| DELETE | `/api/listings/:id` | आफ्नो विज्ञापन हटाउने (`X-Owner-Token` header चाहिन्छ) |
| POST | `/api/listings/:id/report` | खराब विज्ञापन रिपोर्ट गर्ने |
| GET | `/photos/<file>` | अपलोड भएको फोटो |
| GET | `/api/admin/reports` | रिपोर्टहरू हेर्ने (`X-Admin-Token` चाहिन्छ) |
| POST | `/api/admin/listings/:id/hide` | विज्ञापन लुकाउने (admin मात्र) |
| POST | `/api/listings/:id/conversations` | किन्नेले बेच्नेसँग कुराकानी सुरु गर्ने (`X-User-Token` + `buyerName`) |
| GET | `/api/conversations` | मेरा कुराकानी सूची + नपढेका मेसेज संख्या |
| GET | `/api/conversations/:id/messages?since=&limit=` | मेसेजहरू (पढेपछि unread हट्छ) |
| POST | `/api/conversations/:id/messages` | मेसेज पठाउने |
| POST | `/api/conversations/:id/block` | कुराकानी बन्द गर्ने |
| POST | `/api/conversations/:id/report` | कुराकानी रिपोर्ट गर्ने |
| POST | `/api/conversations/:id/call` | भ्वाइस/भिडियो कल निम्तो (`type: voice\|video`) — अनुमान गर्न नसकिने Jitsi कोठा बनाई च्याटमा निम्तो मेसेज हाल्छ |
| GET | `/` | सार्वजनिक वेबसाइट (नेपाली किनबेच UI, SEO सहित) |
| GET | `/robots.txt`, `/sitemap.xml` | Google खोजका लागि |

विज्ञापन हाल्दा सर्भरले `ownerToken` एकपटक दिन्छ — एपले त्यो फोनमा राख्छ,
पछि आफ्नो विज्ञापन हटाउन त्यही चाहिन्छ। सर्भरमा token को hash मात्र रहन्छ।

**च्याट (किन्ने ↔ बेच्ने):** खाता/OTP छैन। किन्नेको फोनले आफैँ लामो
token बनाउँछ (`X-User-Token`, सर्भरमा hash मात्र) र नाम देखाउँछ; बेच्ने
विज्ञापनको `ownerToken` बाट चिनिन्छ (`X-Owner-Tokens` मा आफ्ना सबै
विज्ञापनका token)। तेस्रो मान्छेले कुराकानी हेर्न/लेख्न सक्दैन (403)।
नमुना विज्ञापनमा मेसेज गर्न मिल्दैन। मेसेज बढीमा १००० अक्षर, घण्टामा
६० मेसेज / २० नयाँ कुराकानीको सीमा छ। नयाँ मेसेज एपले केही-केही
सेकेन्डमा सोधेर (polling) ल्याउँछ — **push notification अझै छैन**,
त्यसैले एप नखोलेसम्म नयाँ मेसेजको सूचना आउँदैन। च्याट मेसेज सर्भरको
डेटाबेसमा रहन्छन्; विज्ञापन हटाउँदा त्यसका मेसेज पनि हट्छन्।

जाँच (validation): जिल्ला (७७ मध्ये एक), वर्ग, दररेट, नेपाली मोबाइल नम्बर
(९८/९७/९६ बाट सुरु हुने १० अंक; देवनागरी अंक पनि चल्छ), फोटोको प्रकार/आकार,
र एउटै IP बाट घण्टामा १० विज्ञापन / २० रिपोर्टको सीमा।

## आफ्नो कम्प्युटरमा चलाउने (Run locally)

```sh
cd server
python3 server.py            # http://localhost:8000
python3 test_api.py          # पूरा परीक्षण (५६ जाँच, च्याट/कल/वेबसाइटसहित)
```

## Settings (environment variables)

| नाम | अर्थ | Default |
|---|---|---|
| `PORT` | पोर्ट | `8000` |
| `HOST` | bind ठेगाना | `0.0.0.0` |
| `DB_PATH` | SQLite फाइल | `./data/kisan.db` |
| `UPLOAD_DIR` | फोटो फोल्डर | `./data/uploads` |
| `ADMIN_TOKEN` | admin पासवर्डजस्तो token (लामो, गोप्य राख्नुहोस्) | खाली = admin बन्द |
| `PRIVACY_DEVELOPER` | गोपनीयता पेजमा विकासकर्ताको नाम | placeholder |
| `PRIVACY_EMAIL` | सम्पर्क इमेल | placeholder |
| `PRIVACY_DATE` | नीतिको मिति | placeholder |

## इन्टरनेटमा राख्ने (Deploy) — तपाईंको खाता चाहिन्छ

**महत्त्वपूर्ण:** सर्भर राख्न तपाईं आफैँले होस्टिङ सेवामा खाता खोल्नुपर्छ।
कुनै सेवा अहिले खोलिएको छैन, पैसा पनि तिरिएको छैन। खाता खोलेपछि
सर्भरको ठेगाना (URL) Muse लाई दिनुहोस्, एप त्यही ठेगानासँग बनाएर दिन्छ।

### विकल्प १: Render (सजिलो, तर निःशुल्कमा डाटा हराउँछ)
1. render.com मा खाता खोल्नुहोस्।
2. New → Web Service → यो `server/` फोल्डरको Dockerfile छान्नुहोस्
   (`render.yaml` पनि तयार छ)।
3. Environment मा `ADMIN_TOKEN`, `PRIVACY_DEVELOPER`, `PRIVACY_EMAIL`,
   `PRIVACY_DATE` भर्नुहोस्।
4. **इमानदार सीमा:** निःशुल्क tier मा फाइलहरू स्थायी हुँदैनन् — सर्भर
   restart हुँदा विज्ञापन र फोटो हराउँछन्, र १५ मिनेट नचलेपछि सर्भर
   सुत्छ (पहिलो अनुरोध ढिलो हुन्छ)। परीक्षणका लागि ठीक छ, वास्तविक
   प्रयोगका लागि persistent disk (सशुल्क) वा VPS चाहिन्छ।

### विकल्प २: Railway / Fly.io
Dockerfile बाटै deploy हुन्छ। दुवैमा volume जोडेर `DB_PATH=/data/kisan.db`
र `UPLOAD_DIR=/data/uploads` राख्नुहोस्, नत्र डाटा हराउँछ। निःशुल्क कोटा
सीमित छ, मूल्य पहिले जाँच गर्नुहोस्।

### विकल्प ३: सानो VPS (सबैभन्दा भरपर्दो, ~€४–६/महिना)
```sh
# Ubuntu VPS मा:
sudo apt install python3 docker.io   # वा Docker बिना सिधै python3
docker build -t kisan server/
docker run -d --restart unless-stopped -p 8000:8000 \
  -v kisan-data:/data \
  -e ADMIN_TOKEN='<लामो गोप्य token>' \
  -e PRIVACY_DEVELOPER='<नाम>' -e PRIVACY_EMAIL='<इमेल>' \
  -e PRIVACY_DATE='<मिति>' kisan
```
त्यसपछि Caddy/Nginx बाट HTTPS जोड्नुहोस् (Play Store एपलाई HTTPS चाहिन्छ)।

## भ्वाइस/भिडियो कल र वेबसाइट

**कल:** किन्ने↔बेच्ने कल Jitsi Meet (meet.jit.si) बाट चल्छ — निःशुल्क,
खाता चाहिँदैन, र मोबाइल नेटवर्कमा चाहिने TURN पनि त्यसैले दिन्छ। आफ्नै
WebRTC बनाउँदा ठूलो native library, signaling र सशुल्क TURN चाहिने भएकाले
यो बाटो रोजिएको हो। सर्भरले कलका दुई पक्ष मात्र हुन् भनेर जाँची अनुमान
गर्न नसकिने कोठा बनाउँछ र च्याटमा निम्तो हाल्छ; आवाज/भिडियो सर्भरमा
रहँदैन, रेकर्ड हुँदैन, तर Jitsi (तेस्रो पक्ष) मार्फत जान्छ — गोपनीयता
पेजमा लेखिएको छ। **सीमा:** push notification छैन, त्यसैले एप/वेबसाइट
नखोलेसम्म कलको घण्टी बज्दैन; अर्को पक्षले च्याट निम्तोबाट जोडिनुपर्छ।

**वेबसाइट:** `/` मा यही API प्रयोग गर्ने नेपाली वेबसाइट छ — खोज/जिल्ला/
वर्ग छान्ने, विवरण, फोटोसहित विज्ञापन हाल्ने, फोन/WhatsApp, च्याट र कल।
नमुना विज्ञापन वेबसाइटमा देखाइँदैन (वास्तविक विज्ञापन मात्र); नमुना एपमा
मात्र छन्। SEO: Nepali title/meta, Open Graph, canonical, `/robots.txt`,
`/sitemap.xml`। **Google मा देखिन** Search Console मा साइट प्रमाणित गरी
sitemap पठाउनुपर्छ (प्रयोगकर्ताको Google खाता चाहिन्छ) र त्यसपछि पनि
index हुन दिनदेखि हप्तासम्म लाग्न सक्छ — यो सर्भरले मात्र गर्न सक्दैन।

## अझै बाँकी / सीमा (Not production-hardened yet)

- प्रयोगकर्ता खाता / OTP login छैन — विज्ञापन हाल्न token मात्र छ, त्यसैले
  नक्कली विज्ञापन रोक्न rate limit र रिपोर्ट/लुकाउने व्यवस्था मात्र छ।
- Moderation dashboard छैन — रिपोर्ट API बाट मात्र हेर्न मिल्छ।
- Backup व्यवस्था छैन — `data/` फोल्डरको नियमित backup आफैँ गर्नुपर्छ।
- च्याट/कलमा push notification छैन (polling मात्र) — कलको घण्टी एप बन्द हुँदा बज्दैन र खाता/OTP छैन —
  फोन हराए/एप हटाए पुराना कुराकानी फर्किँदैनन्।
