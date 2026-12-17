# Adatkezelés

Ez az Ogygia nyilvános bemutató- és letöltőoldala. Az analitika csak ezt a weboldalt érinti, a leveleidet és a vaultodat nem.

## Opcionális analitika

A Google Analytics 4 csak az Elfogadom választás után töltődik be. Előtte és elutasításkor nem küldünk analitikai kérést. Csak az analitikai tárolás engedélyezett; a hirdetési jelek (ad_*) tiltottak maradnak.

Az oldalmegnyitásokat (page_view), a letöltési kattintásokat (download_click) és a más külső linkekre kattintásokat (outbound_click) mérjük. Az oldal címét lekérdezés és töredék nélkül küldjük; a linkekből csak a cél hostneve, alkalmazáscsomagoknál a platform és a verzió kerül a mérésbe. Teljes letöltési URL-t, fájlnevet és letöltési kulcsot nem küldünk.

A választásodat 180 napig tároljuk a vj-consent és vj-consent-explicit sütikben. A beállítás közös az azonos fődomainhez tartozó, részt vevő nyilvános VargaJoe-oldalakon: a .vargajoe.hu és a .vargajoe.eu külön választást tárol. Nyelvváltáskor nem adunk át hozzájárulást a két fődomain között. A korábbi, ezen a hoston mentett localStorage-választást egyszer vesszük át, ha még nincs közös beállítás; egy meglévő közös elutasítást nem ír felül régi elfogadás.

A korábbi elutasítás megőrzésére átmenetileg a vj-consent-legacy-denied sütit is használhatjuk, legkésőbb 2027. május 24-ig.

## Visszavonás

Nyisd meg a láblécben a Sütibeállításokat, és válaszd az Elutasítom gombot. Ez leállítja a további mérést, és az azonos fődomainhez tartozó, részt vevő oldalakon is érvényes. A böngészőből elérhető analitikai sütiket töröljük. A másik fődomain megtartja a saját választását; ha mindkettőn le szeretnéd állítani a mérést, mindkettőn válaszd az Elutasítom gombot.

## Tárhely és letöltések

Az oldalt a Netlify szolgálja ki, amely a működtetéshez kapcsolati és kérési adatokat kezelhet. A ZIP-ek letöltési linkjei külső szolgáltatóhoz vezethetnek. Az ellenőrzőösszeg-fájl erről a weboldalról tölthető le. A külső szolgáltatók saját adatvédelmi szabályai érvényesek.

[Google](https://policies.google.com/privacy) · [Netlify](https://www.netlify.com/privacy/)

[Vissza a nyitóoldalra](/)
