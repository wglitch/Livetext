# Livetext på Garageservern

Livetext transkriberar radio och inspelade avsnitt från SVT Play, upp till tre olika radiokanaler samtidigt. SVT-jobb körs separat. Prototypen kör KB-Whisper Base med CPU och int8. Första starten hämtar modellfiler från Hugging Face. Ljudet avkodas i minnet på Garageservern. Databasen sparar varje jobb med text och tidskoder i 48 timmar efter att det avslutats.

## Starta med Docker Compose

Klona repot, gå till mappen garage och skapa en lokal .env med LIVETEXT_PASSWORD. Välj ett starkt lösenord. Filen ignoreras av Git.

    git clone https://github.com/wglitch/Livetext.git
    cd Livetext/garage
    umask 077
    printf 'LIVETEXT_PASSWORD=%s\n' "$(openssl rand -hex 24)" > .env
    docker compose up -d --build

Öppna http://127.0.0.1:8765 på Garageservern. Användarnamnet är livetext. Hämta lösenordet från den lokala .env-filen.

Om du redan kan köra SSH till Garageservern kan du öppna samma adress från din dator efter att ha kört följande med ditt värdnamn.

    ssh -L 8765:127.0.0.1:8765 användare@garageserver

För kollegor utanför hemnätet kan en utgående HTTPS-tunnel med åtkomstkontroll peka på http://127.0.0.1:8765 på Garageservern. Compose publicerar porten på serverns loopback. Tunneln ingår inte i prototypen.

## Uppdatera i PowerShell

Stoppa Livetext med Ctrl+C i fönstret där Python körs. Kör från mappen garage.

    git pull --ff-only
    .\.venv\Scripts\python.exe -m pip install -r requirements.txt
    .\.venv\Scripts\python.exe app.py

## Starta och följ ett jobb

Välj en radiokanal på startsidan. För SVT Play klistrar du in en avsnittslänk
och väljer hela programmet eller ett snabbprov. Varje körning får en egen
länk och visas på startsidan medan den pågår och i 48 timmar efteråt.
Öppna respektive jobblänk för att stoppa just det jobbet. Stjärnor är gemensamma
för alla som följer jobbet och gallras tillsammans med transkriberingen.

Livetext klassificerar radioljud lokalt med YAMNet. Block som bedöms vara
musik behåller uppspelningslänken med tom transkribering. Vid osäkerhet körs
transkribering. Vid första starten av radion hämtas modellen automatiskt.

Radioljud spelas i Livetext när SR erbjuder uppspelning från tidskoden. SVT-block
öppnar rätt position i SVT Play. Äldre radiotext från föregående version
samlas per kanal under Tidigare historik, eftersom start och stopp för
de tidigare körningarna saknas.
