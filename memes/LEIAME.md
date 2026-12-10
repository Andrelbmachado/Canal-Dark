# Clipes dos memes

Os estilos `meme_shrek` e `meme_dicaprio` montam um vídeo de comparação: a faixa com o texto em cima e, embaixo, duas metades. Numa fica a capa do vídeo captado (a miniatura dele ou, sem miniatura, um quadro do vídeo); na outra, o clipe do meme. Do vídeo captado só entra essa imagem: o vídeo final dura o tamanho do clipe e usa o som do clipe.

Os clipes não vêm no repositório. Você recorta cada um e salva nesta pasta, com o nome do campo `clipe` do `memes/<nome>.yaml`:

| Estilo | Clipe | Config | A cena |
|---|---|---|---|
| `meme_shrek` | `memes/shrek.mp4` | `memes/shrek.yaml` | o Shrek em close levantando a cabeça devagar, com cara de "o plano deu certo" (confira se é a cena que você usa) |
| `meme_dicaprio` | `memes/dicaprio.mp4` | `memes/dicaprio.yaml` | o Rick Dalton (Leonardo DiCaprio) de *Era uma vez em… Hollywood* (2019), sentado, apontando para a TV: "eu reconheço essa referência" |

Por padrão (`imagem_em: cima`), a capa fica em cima e o clipe embaixo. Com `imagem_em: baixo`, fica o contrário.

## Enquanto falta o clipe

- No menu de estilo da aba Edição, o estilo aparece como "Meme do Shrek (indisponível)" (ou "Meme do DiCaprio (indisponível)") e não dá para escolher. O menu não diz o motivo: é a falta do clipe `memes/shrek.mp4` (ou `memes/dicaprio.mp4`).
- O sorteio não escolhe o estilo: o peso dele passa para o `faixa_cima`, o estilo em que o vídeo sairia. Nos canais `politica`, `tecnologia` e `jogos`, sem os dois clipes, um vídeo de fonte com `tom: meme` sai em `comentario` (peso 0.4) ou em `faixa_cima` (0.3 + 0.3 = 0.6), e o mesmo estilo continua sem sair 3 vezes seguidas no canal.
- Um vídeo que já estava marcado com o estilo (por exemplo, porque o clipe foi apagado depois) sai em `faixa_cima`, com um aviso no log.
- Ao colocar o clipe, não precisa reiniciar: o próximo vídeo editado já pode usar o estilo. Se o menu do painel ainda mostrar "(indisponível)", recarregue a página.

## Como deve ser o clipe

- **Limpo:** sem legenda, sem texto por cima e sem marca d'água. O texto vai na faixa: ele sai do título do vídeo captado, ou do que você escrever na aba Edição.
- **De 3 a 10 segundos.** O vídeo final tem a duração do clipe, e o Facebook recusa Reels com menos de 3 s: corte pelo menos 3,5 s para ter folga. Quanto mais curto, menor o risco com direitos autorais; de 4 a 6 s costuma bastar para a piada.
- **Som:** o vídeo final usa o som do clipe; clipe sem som dá vídeo mudo. A trilha original do filme é o que mais chama reivindicação de direitos autorais. Para correr menos risco, corte sem o som (veja o exemplo abaixo), sabendo que o vídeo sai mudo.
- **Enquadramento:** cada metade da tela tem 1080 px de largura e de 690 a 810 px de altura, conforme as linhas do texto. O clipe é ampliado até cobrir a metade e cortado a partir do centro, então prefira um clipe deitado (16:9 ou 4:3) com o personagem no meio. De um clipe em pé, sobra só a parte do meio.
- **Arquivo:** MP4 com vídeo H.264 e som AAC é o mais garantido. De 720p para cima.

## Exemplo: recortar um trecho com yt-dlp e ffmpeg

Rode na pasta do v2, com o `.venv` ativo (`source .venv/bin/activate`), porque o yt-dlp vem nele:

```bash
# 1. baixe o vídeo de onde sai o meme (troque o link)
yt-dlp -f "bv*[ext=mp4]+ba[ext=m4a]/b[ext=mp4]" -o memes/original.mp4 "https://www.youtube.com/watch?v=..."

# 2. recorte 4 segundos a partir de 1min23s (escolha um trecho limpo, sem texto)
ffmpeg -ss 00:01:23 -i memes/original.mp4 -t 4 -c:v libx264 -crf 18 -pix_fmt yuv420p \
  -c:a aac -b:a 160k -movflags +faststart memes/shrek.mp4

# 3. confira a duração, em segundos: deve ficar entre 3 e 10
ffprobe -v error -show_entries format=duration -of csv=p=0 memes/shrek.mp4

# 4. assista e, se estiver bom, apague o vídeo original
open memes/shrek.mp4
rm memes/original.mp4
```

- **Sem o som do filme:** no passo 2, troque `-c:a aac -b:a 160k` por `-an`.
- **Para achar o início:** anote no navegador o minuto e o segundo em que o trecho começa. O `-ss` aceita décimos, como `00:01:23.5`.
- **Para o DiCaprio:** é o mesmo comando, com o trecho dele e a saída `memes/dicaprio.mp4`.

Se o clipe estiver corrompido, o vídeo que caiu nesse estilo vai para "erro", com uma mensagem que começa com "o ffprobe não conseguiu ler shrek.mp4". Troque o clipe e clique em "Tentar de novo" no vídeo.

## Direitos autorais

- O Brasil não tem "fair use". A Lei 9.610/98 só libera citar trechos com crédito e fazer paródia. Memes com cenas de filme são tolerados na prática, mas o Content ID do YouTube pode reivindicar ou bloquear o vídeo.
- Para diminuir o risco: trecho curto, sem a trilha original, e um texto na faixa que dê um sentido novo à cena.
- Você responde pelos trechos que usar. Os clipes ficam só no seu Mac: não faça commit deles.

## Outro meme

1. Salve o clipe em `memes/<nome>.mp4` e crie `memes/<nome>.yaml`:
   ```yaml
   clipe: <nome>.mp4
   imagem_em: cima   # cima: a capa em cima e o clipe embaixo; baixo: o contrário
   ```
2. Crie `estilos/meme_<nome>.yaml`:
   ```yaml
   rotulo: "Meme do <nome>"
   tipo: meme
   meme: <nome>
   ```
3. Acrescente `meme_<nome>` com um peso na tabela `estilos:` dos canais que vão usá-lo, em geral na de `meme`. Cada tabela continua somando 1.0; se não somar, a plataforma não abre e diz qual tabela está errada.
4. Reinicie a plataforma: os YAMLs de `memes/` e `estilos/` só são lidos na partida.
