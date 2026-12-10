# Canal Dark

Canais "dark" (sem rosto) tocados por scripts no seu próprio Mac. A plataforma capta Shorts de outros canais, sempre com crédito, guarda tudo no Google Drive, edita cada vídeo num estilo 9:16 e publica sozinha no YouTube, no Instagram, no Facebook e no TikTok. Você acompanha e comanda tudo num painel em http://localhost:8001.

Nenhuma IA escreve, narra ou escolhe nada: o texto da faixa sai do título original por regras fixas. A única exceção, opcional, é a legenda palavra por palavra do estilo karaokê, que o faster-whisper faz no próprio computador.

![Painel](docs/painel.png)

**Guias:** [contas, chaves e Drive](docs/contas.md) · [clipes dos memes](memes/LEIAME.md) · [especificação](docs/superpowers/specs/2026-10-17-plataforma-3-abas-design.md) · [plano de implementação](docs/superpowers/plans/2026-10-17-plataforma-v2.md)

## Princípios

- **Nada pago.** Ferramentas livres e as cotas grátis das APIs oficiais. Nenhuma IA paga, nenhum LLM.
- **Crédito sempre.** Toda legenda leva `Créditos: @autor (link)`, e cada fonte fica marcada como "autorizado" ou "sem permissão".
- **Tudo local.** Tokens e chaves ficam no chaveiro do macOS, nunca no repositório nem no banco. O painel só responde no próprio Mac.
- **Um canal = um YAML.** Vêm 4 prontos em `canais/`: `politica`, `tecnologia`, `jogos` e `bebes_gatos`.

## Como funciona

```mermaid
flowchart LR
    F[Fontes<br/>YouTube, TikTok, Instagram,<br/>Pexels, Pixabay] --> C[Captação<br/>yt-dlp]
    C -->|1-captados| D[(Google Drive)]
    D -->|pacote de 15<br/>2-em-edicao| E[Edição<br/>FFmpeg + Pillow]
    E --> P[Publicação<br/>YouTube, Instagram,<br/>Facebook, TikTok]
    P -->|3-publicados| D
```

O painel tem uma aba por etapa. Em cada uma, "trabalhadores" tiram um vídeo da fila, fazem a sua parte e o deixam na fila seguinte:

| Aba | O que acontece |
|---|---|
| **Captação** | A cada 30 min (`intervalo_captacao_min`), lê as fontes de cada canal, dá uma nota a cada vídeo e baixa os melhores com o yt-dlp. O vídeo e o `info.json` sobem para `<canal>/1-captados/` no Drive e saem do disco; só a capa fica, para a prévia. |
| **Edição** | Quando o pacote do canal termina, separa os próximos 15 vídeos (maior nota primeiro, depois os mais antigos), move no Drive para `2-em-edicao/`, desce um por vez para o disco e monta o estilo com o FFmpeg. |
| **Publicação** | Nos horários do canal, sobe o vídeo para cada rede. Depois, o final vai para `3-publicados/AAAA-MM-DD/` no Drive, o original sai do Drive e a cópia local é apagada. |

Os estados de um vídeo, na ordem: `descoberto`, `baixando`, `baixado`, `enviando`, `no_drive`, `separado`, `descendo`, `pronto`, `editando`, `editado`, `publicando`, `publicado`, `arquivando` e `arquivado`. Fora dessa linha ficam `erro` (com o botão "Tentar de novo"), `revisar` (só com `revisar_antes_de_publicar: true`) e `descartado`.

- **Nota, sem IA:** views por hora (em escala log), mais um bônus para vídeo com menos de 48 h, para título com uma `palavras_chave` do canal ou com um termo em alta no Google Trends Brasil, e um bônus pequeno para fonte autorizada.
- **Filtros:** de 5 a 180 s, sem live, nunca visto antes e sem `palavras_proibidas` no título. Entram no máximo `captar_por_dia` vídeos por canal por dia (padrão 20), sempre os de maior nota.
- **Pacote:** cada canal edita e publica um pacote de até 15 vídeos por vez, e o próximo só desce quando o atual termina. Um vídeo em `erro` ou `descartado` não segura o pacote; um em `revisar` segura, de propósito. O primeiro pacote pode sair menor que 15, porque leva o que já estiver no Drive na hora. Com `max_por_dia: 4`, um pacote de 15 leva uns 4 dias para ser publicado.
- **Estoque:** a captação de um canal espera quando ele tem `estoque_max` vídeos na aba Captação (padrão 60), quando já captou `captar_por_dia` vídeos desde 00:00 ou quando o Google Drive passa de 90% de uso. Isso protege os 15 GB do Drive grátis.
- **Se a plataforma cair:** ao ligar de novo, todo vídeo que ficou no meio de uma etapa volta para a fila dela (`editando` volta para `pronto`, `enviando` para `baixado` e assim por diante) e a etapa recomeça.

O painel:
- **Topo:** as abas, o filtro de canal, o selo "ensaio", "Buscar agora", "Pausar tudo" e o indicador de conexão. Cada aba tem também o seu botão de pausa.
- **Captação:** as fontes do canal (colar link ou busca, tom, autorizado ou sem permissão, mover para outro canal, remover), a lista "Em alta agora no Brasil", o medidor do Drive, o estoque e as prévias com barra de progresso.
- **Edição:** "Pacote N · X de 15" por canal e as prévias 9:16. Em cada uma, o menu de estilo, o texto da faixa, "Refazer", "Aprovar" (só em `revisar`) e "Descartar".
- **Publicação:** a fila com o próximo horário de cada vídeo, a conta de cada rede (ou "não publicar"), "Publicar agora", os links do que já saiu e o quadro "Contas", com o comando para conectar cada uma.
- **Log ao vivo** embaixo das abas. Clicar numa prévia abre o vídeo com som e os dados.

## Instalação no macOS

O v2 roda numa pasta própria, ao lado do v1. O v1 continua na pasta antiga, na porta 8000, e o v2 usa a porta 8001. Cada pasta tem o seu `dados/` (banco, vídeos e Drive local), então os dois não se misturam.

1. **Ferramentas** (uma vez só). O `ffmpeg-full` traz a libass, que o karaokê usa (o `ffmpeg` comum do Homebrew vem sem ela). O Deno é o que o yt-dlp usa para baixar do YouTube. O rclone fala com o Google Drive.
   ```bash
   brew install uv ffmpeg-full deno rclone
   echo 'export PATH="/opt/homebrew/opt/ffmpeg-full/bin:$PATH"' >> ~/.zshrc
   ```
   Abra um terminal novo e confira: `ffmpeg -hide_banner -filters | grep -w ass` tem que mostrar uma linha com `ass`.

2. **A pasta do v2**, criada a partir da pasta do v1:
   ```bash
   cd ~/caminho/do/Canal-Dark          # a pasta do v1
   git fetch origin feat/v1
   git worktree add ../canal-dark-v2 origin/feat/v1
   cd ../canal-dark-v2
   ```

3. **Python 3.12 e o pacote**, num `.venv` só do v2:
   ```bash
   uv python install 3.12
   uv venv --seed --python 3.12 .venv
   source .venv/bin/activate
   pip install -e ".[ml]" "yt-dlp[default]"
   chflags nohidden .venv/lib/python3.12/site-packages/*.pth
   canaldark --help
   ```
   - O `[ml]` traz o faster-whisper, só para a legenda do karaokê. Sem ele tudo funciona, e o karaokê sai sem legenda, com um aviso no log. Na primeira legenda, ele baixa o modelo `small` (algumas centenas de MB).
   - O `yt-dlp[default]` traz o `yt-dlp-ejs`, que o yt-dlp usa junto com o Deno no YouTube.
   - O `chflags` evita o erro `No module named 'canaldark'`: o macOS às vezes marca os arquivos `.pth` do `.venv` como ocultos, e o Python não lê `.pth` oculto. Se o erro voltar depois de reinstalar, rode o `chflags` outra vez.

Em todo terminal novo, entre na pasta e ative o `.venv`: `cd ~/caminho/do/canal-dark-v2 && source .venv/bin/activate`.

Para atualizar o v2 depois, pare a plataforma e rode:
```bash
git fetch origin feat/v1
git switch --detach origin/feat/v1
pip install -U -e ".[ml]" "yt-dlp[default]"
chflags nohidden .venv/lib/python3.12/site-packages/*.pth
```

No Linux, o `canaldark run` também funciona (FFmpeg com `sudo apt install ffmpeg`); só o serviço é do macOS.

## Primeiro uso: ensaio

```bash
canaldark run --ensaio
```

Abra http://localhost:8001. O terminal mostra `Canal Dark rodando: abra http://localhost:8001 (ensaio: nada é publicado de verdade)`.

O ensaio faz tudo, inclusive o ciclo do Drive, mas em vez de publicar copia cada vídeo para `dados/ensaio/`: um MP4 por rede, com um `.txt` ao lado que tem o título, a legenda e as hashtags. Assista a alguns antes de publicar de verdade.

- Sem configurar nada, o "Drive" é a pasta `dados/drive/CanalDark/`. Com `tipo: rclone` em `plataforma.yaml` (veja "Google Drive de verdade"), o ensaio já usa o Google Drive de verdade; só as redes ficam de fora.
- A publicação segue os horários de cada canal mesmo no ensaio. Para ver um vídeo fechar o ciclo na hora, use "Publicar agora" na aba Publicação.
- O canal `bebes_gatos` usa o Pexels e o Pixabay. Sem as chaves, o log avisa "chave do Pexels não configurada" e as outras fontes seguem. As chaves são grátis: veja [docs/contas.md](docs/contas.md).
- `dados/ensaio/` só cresce: apague o que já viu de vez em quando.
- Pare com Ctrl+C. Se um download do yt-dlp, um envio ao YouTube ou uma transcrição estiver no meio, a plataforma pode esperar ele acabar antes de sair.

**O v1 e o v2 usam o mesmo chaveiro.** Os tokens ficam no chaveiro do macOS com o nome `<rede>:<conta>`, e as duas versões leem dali. Uma conta com o mesmo nome nas duas (o v1 usa `gta6`, `ia` e `politica`) é a mesma conta para as duas. No ensaio isso não importa, porque nada é publicado. Antes de publicar de verdade com o v2, pare o v1, ou os dois vão postar nas contas de mesmo nome.

## Onde ficam as configurações

| Arquivo | O que tem |
|---|---|
| `plataforma.yaml` | a porta do painel (8001), o tamanho do pacote (15), o Drive (`tipo: pasta` ou `rclone`, `limite_uso`, `manter_originais`) e o país da lista "Em alta" |
| `canais/<id>.yaml` | um canal por arquivo, com o `id` igual ao nome do arquivo |
| `estilos/<nome>.yaml` | os 7 estilos de edição |
| `memes/<nome>.yaml` | os memes; o clipe de cada um você coloca ao lado (veja abaixo) |
| `dados/` | o que a plataforma gera: o banco `plataforma.db`, os vídeos em trabalho, `ensaio/`, o Drive local e os logs do serviço. Fica fora do git |

Os campos de um canal:

| Campo | Para quê |
|---|---|
| `fontes` | de onde vêm os vídeos (também dá para editar na aba Captação) |
| `intervalo_captacao_min`, `captar_por_dia`, `estoque_max` | de quanto em quanto tempo busca, quantos vídeos entram por dia e quantos podem esperar na aba Captação |
| `palavras_chave`, `palavras_proibidas` | sobem a nota ou barram o vídeo pelo título |
| `estilos` | a chance de cada estilo, numa tabela para fontes de tom `serio` e noutra para `meme`; cada tabela soma 1.0 |
| `manchete_padrao` | frases de reserva, usadas em rodízio quando o título não serve de texto |
| `texto_base` | o texto da faixa de baixo no estilo `faixa_dupla` |
| `horarios`, `max_por_dia` | quando o canal publica (horário de Brasília, com tolerância de 60 min) e quantos vídeos por dia |
| `contas` | a conta de cada rede, com o mesmo nome usado no `canaldark auth` |
| `hashtags` | vão no fim da legenda |
| `regras`, `pausa_eleitoral` | a pausa eleitoral (veja os avisos) |
| `revisar_antes_de_publicar` | com `true`, o vídeo editado espera você clicar em "Aprovar" |
| `cookies_navegador` | o navegador de onde o yt-dlp lê os cookies (ex.: `chrome`), se o YouTube pedir para confirmar que não é um robô |
| `tiktok_modo` | `rascunho` (o padrão) ou `publicar`, depois da auditoria do TikTok |

Os tipos de fonte:

| Tipo | Exemplo | Observação |
|---|---|---|
| `youtube_canal` | `url: https://www.youtube.com/@GaiaMemes` | lê a aba Shorts do canal |
| `youtube_busca` | `busca: "GTA 6"` | traz vídeos desta semana (o YouTube tirou a ordem por data); com `so_creative_commons: true`, busca só vídeos Creative Commons e confere a licença antes de baixar |
| `tiktok_perfil` | `url: https://www.tiktok.com/@perfil` | pode precisar de `cookies_navegador` |
| `instagram_perfil` | `url: https://www.instagram.com/perfil/` | experimental: o Instagram bloqueia com frequência |
| `pexels`, `pixabay` | `busca: "cute cat"` | API grátis, só vídeos em pé; precisa da chave |

Cada fonte tem `tom: serio` ou `meme`, que escolhe a tabela de estilos, e `autorizado: true` ou `false`. O padrão é `false`, que aparece como "sem permissão" na aba.

Os estilos:

| Estilo | Como fica |
|---|---|
| `faixa_cima` | faixa branca em cima com o texto preto (300, 420 ou 540 px, conforme as linhas) e o vídeo no resto da tela; o crédito vai pequeno no canto da faixa |
| `faixa_dupla` | faixa com o texto em cima, o vídeo no meio e uma faixa embaixo com o `texto_base` e o crédito |
| `comentario` | o próprio vídeo borrado de fundo e um cartão branco de comentário (avatar, @autor e o texto) com o vídeo dentro |
| `borrado` | o vídeo inteiro no centro, sobre uma cópia ampliada e borrada, com o texto branco de contorno preto no topo |
| `karaoke` | vídeo em tela cheia, faixa com o texto e legenda palavra por palavra, com a palavra atual em amarelo |
| `meme_shrek`, `meme_dicaprio` | faixa com o texto e, embaixo, a capa do vídeo captado e o clipe do meme, metade cada; dura o tamanho do clipe e usa o som dele |

O sorteio usa a tabela do tom da fonte e evita o mesmo estilo 3 vezes seguidas no canal. Para trocar o estilo ou o texto de um vídeo, use a aba Edição: o vídeo é refeito.

Mudou um YAML à mão? Reinicie a plataforma. As fontes mudadas na aba Captação já valem na próxima busca, sem reiniciar. Para criar um canal, copie um YAML de `canais/`, troque o `id` (igual ao nome do novo arquivo), o `nome`, as `fontes` e as `contas`, e reinicie.

## Clipes dos memes

Os estilos `meme_shrek` e `meme_dicaprio` precisam de um clipe curto e limpo de cada meme: `memes/shrek.mp4` e `memes/dicaprio.mp4`. Os clipes não vêm no repositório. O passo a passo para recortar está em [memes/LEIAME.md](memes/LEIAME.md).

Enquanto falta o clipe, o estilo aparece desabilitado no menu da aba Edição, com o motivo, e o sorteio usa os outros estilos do canal. Ao colocar o clipe, não precisa reiniciar.

## Google Drive de verdade (rclone)

O padrão, `tipo: pasta`, guarda o "Drive" numa pasta do próprio Mac (`dados/drive/CanalDark/`) e serve para testar sem conta nenhuma. Para usar o Google Drive:

1. Crie o projeto do Google Cloud e configure o rclone com o seu próprio client: [docs/contas.md](docs/contas.md), passos 2 e 3. O client compartilhado do rclone deixa de funcionar em 2026.
2. Confira: `rclone about gdrive:` mostra o total, o usado e o livre.
3. Se você já rodou o ensaio com a pasta local, pare a plataforma e leve o que ela guardou para o Google Drive, para os vídeos em andamento acharem os arquivos:
   ```bash
   rclone copy dados/drive/CanalDark gdrive:CanalDark -P
   ```
4. Em `plataforma.yaml`, troque `tipo: pasta` por `tipo: rclone` e ligue a plataforma de novo.

As pastas no Drive, para cada canal:

```text
CanalDark/<canal>/1-captados/<id>.mp4 e <id>.info.json   captados, esperando o pacote
CanalDark/<canal>/2-em-edicao/<id>.mp4                   no pacote atual
CanalDark/<canal>/3-publicados/AAAA-MM-DD/<id>.mp4       os finais já publicados
CanalDark/<canal>/4-originais-usados/                    só com manter_originais: true
```

- Com o rclone, o medidor da aba Captação mostra a porcentagem de uso, e a captação pausa com 90% (`limite_uso: 0.9`).
- Os 15 GB grátis são divididos com o Gmail e o Google Fotos da mesma conta, então use a conta Google nova, só do projeto.
- Depois de publicado, o original sai do Drive. Com `manter_originais: true`, ele e o `info.json` vão para `4-originais-usados/` (ocupa espaço).
- Se o remote não se chamar `gdrive`, mude `remote:` em `plataforma.yaml`, sempre com os dois-pontos no fim.

## Publicar de verdade

1. Conecte as contas e as chaves seguindo [docs/contas.md](docs/contas.md). Conectar uma conta não precisa reiniciar a plataforma.
2. Na aba Publicação, o quadro "Contas" mostra cada rede e conta como "conectada", "falta conectar" ou "expirada", com o comando para conectar.
3. Pare o v1 e o ensaio (Ctrl+C) e rode `canaldark run`.
4. Teste com 1 vídeo: clique em "Publicar agora" e abra os links numa janela anônima. Até as auditorias, o YouTube pode deixar o vídeo privado e o TikTok recebe só rascunhos (veja [docs/contas.md](docs/contas.md)).

Como a publicação decide:
- **Destinos:** cada canal publica nas contas de `contas:`. Na aba Publicação, dá para trocar a conta de uma rede ou marcar "não publicar" só num vídeo.
- **Horários:** os `horarios` e o `max_por_dia` do canal, com tolerância de 60 min. Um vídeo de nota muito alta (12 ou mais) sai sem esperar o horário, dentro do `max_por_dia`. "Publicar agora" ignora o horário, mas não a pausa eleitoral, as contas nem os limites.
- **Conta não conectada:** o vídeo vai para as redes conectadas e as outras ficam como "pulado". Se nenhuma conta do canal está conectada, a publicação do canal fica parada com um aviso no log, e nada é arquivado sem ter saído em alguma rede.
- **Limites:** Instagram 25 posts em 24 h por conta, Facebook 30 em 24 h por Página, TikTok 15 em 24 h por conta e YouTube 90 por dia somando todos os canais (a cota de envios é do projeto do Google). No limite, o vídeo espera.
- **Legenda:** o texto da faixa, `Créditos: @autor (link)` e as `hashtags` do canal. É a mesma em todas as redes.

## Deixar sempre ligada (serviço do macOS)

O serviço é um LaunchAgent do macOS: liga a plataforma quando você entra no Mac e a religa sozinha se ela cair. Rode na pasta do v2, com o `.venv` criado e o pacote instalado:

```bash
canaldark servico instalar --ensaio     # enquanto testa
canaldark servico instalar              # publicando de verdade
canaldark servico remover               # para e apaga o serviço
```

- Antes de instalar, pare o `canaldark run` desta pasta (Ctrl+C). Com o serviço ligado, um `canaldark run` na mesma pasta recusa com "a plataforma já está rodando nesta pasta".
- O `instalar` grava `~/Library/LaunchAgents/com.canaldark.plataforma.plist` e mostra o endereço do painel. A porta vem de `--porta` ou de `plataforma.yaml`. Rodar `instalar` de novo troca a configuração anterior, por exemplo para sair do ensaio.
- Os logs do processo ficam em `dados/plataforma.log` e `dados/plataforma.err`. Se o painel não abrir, olhe o `.err`. O log do dia a dia continua no painel.
- Para reiniciar (depois de mudar um YAML ou de atualizar o código): `launchctl kickstart -k gui/$(id -u)/com.canaldark.plataforma`.
- Com o Mac dormindo, nada roda. Para ele não dormir na tomada: `sudo pmset -c sleep 0`.

## Quando algo dá errado

- **Erro num vídeo:** o card mostra a mensagem e o botão "Tentar de novo", que devolve o vídeo para a fila de onde ele saiu. "Descartar" apaga os arquivos locais e o original do Drive, e o vídeo nunca volta, porque o link fica na lista de vistos.
- **Token vencido ou revogado:** o log da Publicação avisa, e a conta aparece como "expirada" no quadro "Contas". Só ela para: as outras seguem, e os vídeos que já saíram nas outras redes esperam por ela em `editado`, segurando o pacote. Rode o `canaldark auth` daquela rede e conta de novo (o comando está no quadro). Depois, no topo do painel, clique em **Retomar tudo**; se o botão estiver como "Pausar tudo", clique nele antes, e ele vira "Retomar tudo". O "Retomar tudo" tira todas as pausas e volta a tentar as contas expiradas. Reiniciar a plataforma também resolve. Para seguir sem a conta, marque "não publicar" naquela rede nos vídeos parados.
- **Limite de posts:** o vídeo espera em `editado`. Quando é a rede que recusa por limite, a conta espera 1 h e tenta de novo.
- **"confirme que não é um robô":** o YouTube bloqueou o yt-dlp. Ponha `cookies_navegador: chrome` (ou `firefox`) no YAML do canal, com uma conta Google descartável logada nesse navegador (nunca a dos canais), e reinicie.
- **O YouTube parou de baixar:** atualize o yt-dlp com `pip install -U "yt-dlp[default]"` e reinicie.
- **Vídeo longo no Facebook:** o Facebook só aceita Reels de 3 a 90 s, e um vídeo mais longo dá erro ao publicar. Na aba Publicação, marque "não publicar" no Facebook desse vídeo e clique em "Tentar de novo".
- **Drive com 90% ou mais:** a captação pausa com um aviso. Libere espaço, por exemplo apagando dias antigos de `3-publicados/`.
- **Mensagens do `canaldark run`:**
  - "a porta 8001 já está em uso": feche o programa que usa a porta ou escolha outra com `--porta`.
  - "a plataforma já está rodando nesta pasta": há outro `canaldark run` ou o serviço; pare o outro (o serviço sai com `canaldark servico remover`).
  - "ffmpeg e ffprobe não encontrado": `brew install ffmpeg-full` e o `PATH` da instalação.
- **`No module named 'canaldark'`:** rode o `chflags` da instalação de novo.

## Avisos

- **Crédito não é permissão.** As fontes vêm marcadas "sem permissão" por padrão. Nenhum dos 3 canais de exemplo (@investigapinhel, @AlmanaqueSOS e @GaiaMemes) diz por escrito que permite repost, e três avisos de direitos autorais derrubam um canal. Peça permissão por escrito, guarde a resposta (um print e uma cópia em https://web.archive.org/save) e só então marque a fonte como autorizada. Com `manter_originais: true`, o `info.json` de cada vídeo usado (título, canal, data e licença) fica guardado no Drive.
- **Conteúdo reutilizado.** O YouTube não monetiza repost sem mudança relevante ([política](https://support.google.com/youtube/answer/1311392)) e, desde outubro de 2026, corta o alcance de Shorts copiados ([Canaltech](https://canaltech.com.br/apps/youtube-muda-algoritmo-e-corta-alcance-de-videos-curtos-copiados/)). A regra de "conteúdo inautêntico" mira vídeos com cara de template. A faixa com o texto e a variação de estilos ajudam, mas não garantem nada.
- **Pausa eleitoral.** Canais com `regras: politica` e `pausa_eleitoral: true` não publicam de 22/10/2026 00:00 a 26/10/2026 23:59 (horário de Brasília), a janela do 2º turno. Essa janela já passou e é a única cadastrada (`canaldark/rules.py`). Desligue com `pausa_eleitoral: false`.
- **Crianças.** O canal `bebes_gatos` usa só material licenciado (Pexels, Pixabay e Creative Commons). Repostar crianças de perfis de terceiros tem risco legal maior (ECA e LGPD).
- **Games.** A Rockstar derruba vazamentos de GTA 6. O canal `jogos` já barra títulos com "leak", "vazado" ou "vazamento".
- **Contas de verdade.** A Meta exige uma pessoa real como administradora das Páginas e proíbe perfis falsos. Em política, o anonimato do canal não protege de ordem judicial. Detalhes em [docs/contas.md](docs/contas.md).

## O que mudou em relação ao v1

| v1 | v2 |
|---|---|
| Um "cérebro" (Claude Code ou Ollama) escrevia manchete e roteiro | Sem IA: o texto vem do título original por regras fixas |
| Narração com a voz Kokoro | Sem narração: fica o áudio original (ou o do clipe, nos memes) |
| Chat com o Claude no painel | Sem chat: o painel tem botões |
| Painel de 3 colunas na porta 8000 | Painel de 3 abas na porta 8001 |
| Fontes de notícia (Google News, RSS, Reddit) | Só fontes de vídeo: YouTube (canal e busca), TikTok, Instagram, Pexels e Pixabay |
| Formatos `noticia`, `meme` e `dialogo` | 7 estilos de edição, sorteados por canal |
| Publicava no YouTube e no Instagram | Publica também no Facebook (Reels de Página) e no TikTok |
| Tudo ficava no disco | Ciclo do Google Drive com pacotes de 15 |
| Canais `gta6`, `ia` e `politica` | Canais `jogos`, `tecnologia`, `politica` e `bebes_gatos` |
| Banco `dados/canaldark.db` | Banco novo, `dados/plataforma.db` (o do v1 fica intocado) |
| Rodava só com o terminal aberto | Serviço do macOS: `canaldark servico instalar` |

A pasta `sons/`, as imagens de `personagens/` e o `cloudflared` não são mais usados.

## Testes

```bash
pip install -e ".[dev]"
python -m pytest -q
```

Os testes não usam a rede: o Drive, o yt-dlp, o rclone e as APIs das redes são falsos. Alguns renderizam vídeos curtos com o FFmpeg de verdade.
