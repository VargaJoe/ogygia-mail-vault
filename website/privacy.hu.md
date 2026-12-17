# Adatkezelés

Ez az Ogygia nyilvános bemutató- és letöltőoldala. Az analitika csak ezt a weboldalt érinti, a leveleidet és a vaultodat nem.

## Opcionális analitika

A Google Analytics 4 csak az Elfogadom választás után töltődik be. Előtte és elutasításkor nem küldünk analitikai kérést. Csak az analitikai tárolás engedélyezett; a hirdetési jelek (ad_*) tiltottak maradnak.

Az oldalmegnyitásokat (page_view), a letöltési kattintásokat (download_click) és a más külső linkekre kattintásokat (outbound_click) mérjük. Az oldal címét lekérdezés és töredék nélkül küldjük. Kattintáskor csak a céloldal domainnevét (például github.com), alkalmazáscsomagoknál a platformot és a verziót is rögzítjük. Teljes letöltési URL-t és fájlnevet nem küldünk az analitikai szolgáltatásnak.

A választásodat 180 napig tároljuk a vj-consent és vj-consent-explicit sütikben. A beállítás közös az azonos fődomainhez tartozó, részt vevő nyilvános VargaJoe-oldalakon: a .vargajoe.hu és a .vargajoe.eu külön választást tárol. Nyelvváltáskor nem adunk át hozzájárulást a két fődomain között. A korábbi, ezen a hoston mentett localStorage-választást egyszer vesszük át, ha még nincs közös beállítás; egy meglévő közös elutasítást nem ír felül régi elfogadás.

A korábbi elutasítás megőrzésére átmenetileg a vj-consent-legacy-denied sütit is használhatjuk, legkésőbb 2027. május 24-ig.

## Visszavonás

Nyisd meg a láblécben a Sütibeállításokat, és válaszd az Elutasítom gombot. Ez leállítja a további mérést, és az azonos fődomainhez tartozó, részt vevő oldalakon is érvényes. A böngészőből elérhető analitikai sütiket töröljük. A másik fődomain megtartja a saját választását; ha mindkettőn le szeretnéd állítani a mérést, mindkettőn válaszd az Elutasítom gombot.

## Tárhely és letöltések

Az oldalt a Netlify szolgálja ki, amely a működtetéshez kapcsolati és kérési adatokat kezelhet. A ZIP-csomagok és a SHA256SUMS fájl letöltési linkjei a GitHub Releases oldalára vezetnek. A hivatkozások megnyitásakor a GitHub adatvédelmi szabályzata érvényes.

[Google](https://policies.google.com/privacy) · [Netlify](https://www.netlify.com/privacy/) · [GitHub](https://docs.github.com/en/site-policy/privacy-policies/github-general-privacy-statement)

[Vissza a nyitóoldalra](/)
