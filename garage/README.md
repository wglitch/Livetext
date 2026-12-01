# Livetext på Garageservern

Livetext transkriberar P1 eller P3, en kanal åt gången. Prototypen kör KB-Whisper Base med CPU och int8. Första starten hämtar modellfiler från Hugging Face. Ljudet avkodas i minnet på Garageservern. Databasen sparar text, tidskod och mätvärden i 48 timmar.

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

## Prova P1 eller P3

1. Välj kanal och klicka på **Starta P1** eller **Starta P3**. Öppna sidan i ett andra fönster och kontrollera att båda visar samma status och text. Stäng det första fönstret medan jobbet pågår.
2. Låt kanalen rulla i tio minuter. Kontrollera att bearbetningstiden oftast ligger under 30 sekunder och att eftersläpningen inte växer.
3. Klicka på **Lyssna 30 s** vid en text som är några minuter gammal. Länken öppnar den befintliga Pages-spelaren vid blockets tidskod. Tryck på **Spela 30 sekunder** där och jämför ljudet med texten. Uppspelningen fungerar så länge SR tillhandahåller ljudet.
4. Klicka på **Stoppa** när testet är klart. Serverloggen finns i docker compose logs -f livetext.

Stängning av webbläsaren påverkar inte jobbet. Efter omstart av tjänsten finns tidigare text kvar och ett nytt jobb behöver startas från sidan.


## Testkanal med musikfilter

Testkanalen använder P3 och har egen historik. Bara Testkanalen kör musikfiltret.
Hela block som bedöms vara musik får tidskod och uppspelningslänk, medan
transkriberingen lämnas tom. Vid osäkerhet körs vanlig transkribering.

Installera filtret en gång i samma Python-miljö som kör Livetext:

    .\.venv\Scripts\python.exe -m pip install -r requirements-test.txt

Vid första starten av Testkanalen hämtas YAMNet-modellen. Ingen token krävs.
Klassificeringen sker lokalt och ljudet sparas inte. Prova gärna både en låt,
ett pratinslag och när programledaren pratar över musik. Vanliga P3 kan användas
som jämförelse. Båda använder samma begränsning till ett jobb åt gången.
