# Contas, chaves e Drive

Este guia é a parte que só você pode fazer: criar as contas dos canais, liberar as APIs e conectar tudo no Canal Dark. Faça uma vez.

**Nada aqui custa dinheiro.** As contas, o projeto do Google Cloud (sem faturamento), os apps da Meta e do TikTok, o rclone e as chaves do Pexels e do Pixabay são grátis.

Antes de começar:
- Os passos marcados com **(termos)** pedem para você aceitar os termos de uso da plataforma. Leia antes de aceitar.
- Rode os comandos `canaldark` na pasta do v2, com o `.venv` ativo (`source .venv/bin/activate`), como no [README](../README.md).
- O nome da conta nos comandos (`politica`, `tecnologia`, `jogos` ou `bebes_gatos`) é o de `contas:` no YAML do canal. É só um rótulo: o token fica no chaveiro do macOS como `<rede>:<conta>`, e o v1 lê o mesmo chaveiro.
- Uma conta conectada passa a valer sem reiniciar a plataforma.
- A análise do app do TikTok leva semanas. Comece por ela assim que o app estiver pronto (passo 6).

## 1. As contas dos canais

Uma conta por tema em cada rede, separada dos seus perfis pessoais:

| Rede | O que criar | Observação |
|---|---|---|
| Google | 1 conta Google nova (ex.: `canaldark.operacao@gmail.com`), dona de 4 canais do YouTube com nome próprio (contas de marca): Política, Tecnologia, Jogos e Bebês e Gatos | O canal de marca mostra o nome dele, não o seu. A mesma conta cuida do projeto do Google Cloud e do Drive |
| Google (opcional) | Uma conta só para o Drive | Se os 15 GB não bastarem |
| Meta | O **seu perfil pessoal real** do Facebook como administrador de 4 Páginas (uma por canal) e de 4 contas profissionais do Instagram, cada uma ligada à Página do mesmo canal | O público vê a Página e o Instagram, não quem administra |
| TikTok | 4 contas, uma por canal, com e-mails novos, e 1 conta de desenvolvedor | Os posts só ficam públicos depois da auditoria do app |
| Cookies do yt-dlp (opcional) | 1 conta Google descartável, logada no navegador de `cookies_navegador` | Nunca a dos canais: usar uma conta com o yt-dlp pode levar ao bloqueio dela |

**A regra da Meta, sem rodeio:** a Meta exige uma pessoa real por trás das Páginas e proíbe perfis falsos. Um perfil falso viola os termos e, quando cai, leva junto as Páginas e as contas ligadas a ele. Use o seu perfil de verdade como administrador: ele não aparece para o público.

- **Pode:** e-mails novos, canais de marca no YouTube, nomes neutros para Páginas e perfis, um portfólio empresarial com nome fantasia e o seu telefone como número de recuperação.
- **Não pode:** perfis pessoais falsos, documentos de terceiros, comprar contas ou burlar verificações. A separação é só pública: o Google e a Meta podem pedir a sua identidade numa verificação, e qualquer pagamento (como o do AdSense) vai para o seu CPF.

### 1.1 Google e YouTube

1. **(termos)** Crie a conta Google nova: https://accounts.google.com/signup
2. **(termos)** Entre no YouTube com ela e crie os 4 canais com nome próprio (contas de marca), um por tema: https://support.google.com/youtube/answer/1646861. Os nomes podem ser os de `nome:` em `canais/*.yaml`, como "Eleições 2026".
3. Em cada canal, ponha foto, banner, descrição e o @handle.

### 1.2 Facebook e Instagram

1. Entre no Facebook com o seu perfil real.
2. **(termos)** Opcional: crie um portfólio empresarial com nome neutro em https://business.facebook.com.
3. **(termos)** Crie as 4 Páginas, uma por canal: https://www.facebook.com/pages/create
4. **(termos)** Crie as 4 contas do Instagram: https://www.instagram.com/accounts/emailsignup/
5. Em cada conta, no app do Instagram: **Configurações > Tipo de conta > Mudar para conta profissional** (Criador de conteúdo ou Empresa).
6. Ligue cada conta do Instagram à Página do mesmo canal. O caminho muda de tempos em tempos: procure "Contas vinculadas" nas configurações da Página, ou "Página" em "Editar perfil" no Instagram.

### 1.3 TikTok

1. **(termos)** Crie as 4 contas, uma por canal, com e-mails novos: https://www.tiktok.com/signup

## 2. Google Cloud: projeto e cliente OAuth

O mesmo projeto serve para o Drive (rclone) e para o YouTube. Faça com a conta Google nova.

1. **(termos)** Entre em https://console.cloud.google.com, aceite os termos do Google Cloud e crie um projeto (ex.: `canal-dark`). Não precisa ativar faturamento nem cadastrar cartão.
2. No menu do console, em **APIs e serviços > Biblioteca**, ative a **Google Drive API** e a **YouTube Data API v3**.
3. **(termos)** Abra o **Google Auth Platform** (a antiga "Tela de consentimento OAuth") e configure o app: nome, e-mail de suporte, público **Externo** e e-mail de contato. Aceite a Política de Dados do Usuário dos Serviços de API do Google.
4. Em **Acesso a dados** (Data Access), adicione os escopos `.../auth/youtube.upload` e `.../auth/drive.file`.
5. Em **Público-alvo** (Audience), clique em **Publicar app** para o status ficar **Em produção**. Em modo de teste, o Google derruba o acesso a cada 7 dias. O app não passa pela verificação do Google, então o login mostra "O Google não verificou este app": clique em **Avançado** e depois em **Acessar ... (não seguro)**. É o seu próprio app.
6. Em **Clientes** (Clients), crie um cliente OAuth do tipo **App para computador**. Baixe o JSON logo na janela de criação e salve na pasta do v2 como `dados/client_secret.json` (crie a pasta `dados/` se ela ainda não existir). Anote também o ID do cliente e a chave secreta: o rclone pede os dois.

Já criou um projeto e um cliente para o v1? Pode usar os mesmos: ative a Google Drive API nele, adicione o escopo `.../auth/drive.file` e copie o `client_secret.json` do `dados/` do v1 para o `dados/` do v2.

## 3. Google Drive com o rclone

O client compartilhado do rclone deixa de funcionar em 2026 ([fórum do rclone](https://forum.rclone.org/t/clientid-automation-winter-is-coming-deadline-closing-in/54145)), então o rclone usa o cliente do passo 2 ([guia do rclone para o Drive](https://rclone.org/drive/)).

1. Rode `rclone config` e responda assim:
   ```text
   n/s/q> n                                  (novo remote)
   name> gdrive
   Storage> drive                            (Google Drive)
   client_id> <ID do cliente do passo 2>
   client_secret> <chave secreta do passo 2>
   scope> 3                                  (drive.file: só os arquivos que o rclone criou)
   service_account_file>                     (Enter, em branco)
   Edit advanced config? y/n> n
   Use web browser to automatically authenticate rclone with remote? y/n> y
   ```
   O navegador abre: entre com a conta Google nova, passe pelo aviso de app não verificado (**Avançado > Acessar**), se ele aparecer, e autorize. De volta ao terminal:
   ```text
   Configure this as a Shared Drive (Team Drive)? y/n> n
   Keep this "gdrive" remote? y/e/d> y
   e/n/d/r/c/s/q> q                          (sair)
   ```
   Com o escopo 3 (`drive.file`), o rclone, e com ele a plataforma, só enxerga os arquivos que o próprio rclone criou; o resto do seu Drive fica fora do alcance dele (você continua vendo tudo pelo site do Drive). Por isso:
   - deixe a plataforma criar a pasta `CanalDark` e as de dentro; não crie nenhuma pelo site do Drive;
   - para levar uma pasta do ensaio para o Drive, use o `rclone copy` do [README](../README.md) ("Google Drive de verdade"), nunca o site.
2. Confira com `rclone about gdrive:`: ele tem que mostrar o total, o usado e o livre (`Total`, `Used` e `Free`). A pausa da captação com 90% de uso e a conferência do Drive antes de cada pacote dependem disso.
3. **Opcional, recomendado: senha no `rclone.conf`.** O rclone guarda o token do Drive em `~/.config/rclone/rclone.conf`, em texto puro. Para criptografar o arquivo, rode `rclone config`, escolha `s` (Set configuration password) e depois `a` (Add Password), digite a senha duas vezes e saia com `q` até fechar o `rclone config`. Depois guarde a mesma senha no chaveiro:
   ```bash
   canaldark auth drive
   ```
   O comando pede a senha sem mostrar na tela e confirma com "Senha do rclone guardada no chaveiro do sistema: …". A plataforma passa a senha só para cada rclone que roda, inclusive no serviço do macOS, e ela vale já na próxima chamada ao Drive. Sem a senha no chaveiro, com o `rclone.conf` criptografado, toda chamada ao Drive falha na hora. Se trocar a senha no `rclone config`, rode `canaldark auth drive` de novo. O `rclone` que você roda no terminal passa a pedir a senha.
4. Em `plataforma.yaml`, troque `tipo: pasta` por `tipo: rclone` e reinicie a plataforma. Se você já rodou o ensaio com a pasta local, leve antes o que ela guardou para o Drive com o `rclone copy` (veja "Google Drive de verdade" no [README](../README.md)).

## 4. YouTube

1. Confira que `dados/client_secret.json` está na pasta do v2.
2. Conecte cada canal:
   ```bash
   canaldark auth youtube politica
   canaldark auth youtube tecnologia
   canaldark auth youtube jogos
   canaldark auth youtube bebes_gatos
   ```
   Em cada um, o navegador abre. Entre com a conta Google nova, escolha **o canal daquele tema** quando o Google perguntar qual conta ou canal usar, passe pelo aviso de app não verificado, deixe marcada a permissão do YouTube e clique em **Continuar**. O terminal mostra `YouTube conectado: conta politica`. Se você cancelar na tela do Google, ele mostra "erro: não consegui conectar o YouTube (politica): a autorização foi cancelada na tela do Google: rode o comando de novo e clique em Continuar"; se a permissão do YouTube ficar desmarcada, ele pede para rodar de novo com ela marcada.

**Privado até a auditoria.** Projetos novos do Google Cloud que enviam vídeos pela API podem ter os envios travados como privados até passarem pela auditoria do YouTube, que é grátis. A documentação do Google se contradiz sobre isso hoje, então teste:

1. Publique 1 vídeo ("Publicar agora" na aba Publicação) e abra o link numa janela anônima. Se o YouTube deixar o vídeo privado ou não listado, o log avisa ("o YouTube deixou o vídeo como privado: projetos do Google Cloud não verificados só publicam vídeos privados até passar na auditoria da API…"), e o vídeo conta como publicado: a plataforma não o envia de novo.
2. **(termos)** Se ele estiver privado, peça a auditoria no formulário "YouTube API Services - Audit and Quota Extension Form": https://support.google.com/youtube/contact/yt_api_form. O formulário pede os dados do projeto do Google Cloud (o número do projeto aparece na página inicial dele) e que o app siga os termos dos serviços de API do YouTube. Explique que é uma ferramenta própria, que envia Shorts com crédito para os seus 4 canais.
3. Enquanto a auditoria não sai, tente deixar os vídeos públicos à mão no YouTube Studio. Se o YouTube travou o vídeo como privado, o Studio pode não deixar mudar; aí só a auditoria resolve, e só para os vídeos seguintes.

**Cota.** O envio de vídeos tem cota própria: 100 por dia por projeto ([videos.insert](https://developers.google.com/youtube/v3/docs/videos/insert)). Os 4 canais dividem essa cota, e o Canal Dark para em 90 por dia para sobrar folga.

## 5. Meta: Facebook e Instagram

Um app da Meta serve para as 4 Páginas e as 4 contas do Instagram. Como você administra todas, o acesso padrão (Standard Access) basta, sem App Review.

1. **(termos)** Entre em https://developers.facebook.com com o seu perfil real, cadastre-se como desenvolvedor e aceite os termos da Plataforma da Meta.
2. **(termos)** Em **Meus apps**, crie um app do tipo **Empresa** e adicione o produto **Instagram**, na opção **API com login do Facebook**. O Canal Dark usa essa, não a de login do Instagram.
3. No **Explorador da Graph API** (Graph API Explorer, no menu **Ferramentas** do site), escolha o seu app e gere um **token de acesso do usuário** com estas permissões:
   - `pages_show_list`, `pages_read_engagement` e `pages_manage_posts`, para o Facebook;
   - `instagram_basic` e `instagram_content_publish`, para o Instagram;
   - `business_management`, se as Páginas estiverem num portfólio empresarial.

   Na janela de login, marque as 4 Páginas e as 4 contas do Instagram.
4. Troque esse token por um de **longa duração** (60 dias): cole no **Depurador de token de acesso** (Access Token Debugger, também no menu **Ferramentas**), clique em **Depurar** e depois em **Estender token de acesso**. Copie o token novo.
5. No Explorador, consulte `me/accounts?fields=id,name,instagram_business_account{id,username}`. Para cada Página, o `id` é o `--page-id`, e o `instagram_business_account.id` é o `--ig-user-id`.
6. Conecte cada canal. Os dois comandos pedem o token sem mostrar na tela: cole o de longa duração.
   ```bash
   canaldark auth facebook politica --page-id <id da Página>
   canaldark auth instagram politica --ig-user-id <id do Instagram>
   ```
   O terminal mostra `Facebook conectado: Página <nome> (conta politica)` e `Instagram conectado: @<usuário> (conta politica)`. Repita para `tecnologia`, `jogos` e `bebes_gatos`.

**Validade dos tokens:**
- **Facebook:** o comando troca o seu token pelo token da Página, que não vence por tempo quando vem de um token de longa duração.
- **Instagram:** o Canal Dark usa o próprio token de longa duração, que vence em cerca de 60 dias. Quando ele vencer, a conta aparece como "expirada" no quadro "Contas" da aba Publicação, e só ela para. Repita os passos 3 e 4, rode `canaldark auth instagram` de novo para cada conta e clique em **Tentar de novo** na linha dela, no quadro "Contas" (reiniciar a plataforma também serve). Ponha um lembrete na agenda a cada 50 dias.

**Limites:** o Facebook aceita Reels de 3 a 90 s e até 30 por Página em 24 h ([Reels de Página](https://developers.facebook.com/documentation/video-api/guides/reels-publishing.md)). No Instagram, o Canal Dark posta até 25 por conta em 24 h; a Meta aceita mais ([publicação de conteúdo](https://developers.facebook.com/documentation/instagram-platform/content-publishing)).

Se os posts saírem mas não aparecerem para quem não está logado, o app pode estar em modo de desenvolvimento: publique o app no painel da Meta, que pede o link de uma política de privacidade.

## 6. TikTok

1. **(termos)** Crie a conta de desenvolvedor em https://developers.tiktok.com e aceite os termos do TikTok for Developers.
2. Em **Manage apps**, crie um app: nome, ícone, categoria, descrição e os links dos termos de uso e da política de privacidade do app. Esses links podem ficar numa página grátis, como o GitHub Pages.
3. Adicione os produtos **Login Kit** e **Content Posting API** e, na Content Posting API, ative o **Direct Post**. Os escopos são `user.info.basic`, `video.upload` e `video.publish`: o Canal Dark pede os três, mesmo no modo rascunho.
4. No Login Kit, escolha a plataforma **Desktop** e cadastre como endereço de retorno (Redirect URI) **exatamente** `http://localhost:8765/callback`. O endereço em `localhost` e o PKCE que o `canaldark auth tiktok` usa só servem num app Desktop. Essa porta é o padrão do comando; se cadastrar outra, passe a mesma com `--porta-retorno`.
5. **(termos)** Envie o app para análise. São 2 etapas: primeiro o acesso aos produtos (dias), depois a auditoria do Direct Post (semanas), que pede um site com termos e política de privacidade e um vídeo de demonstração ([guia da Content Posting API](https://developers.tiktok.com/docs/en/content-posting-api-get-started)). A aprovação não é garantida: uma ferramenta de uso próprio, como esta, pode ser recusada.
6. Com o acesso aos produtos liberado, copie a **Client key** e a **Client secret** do app e conecte cada conta:
   ```bash
   canaldark auth tiktok politica --client-key SUA_CLIENT_KEY
   ```
   O terminal pede a Client secret sem mostrar na tela: cole e tecle Enter. A opção `--client-secret` ainda existe, mas deixa o segredo no histórico do terminal. Depois, o navegador abre o TikTok: entre com a conta **daquele canal** e autorize. A página mostra "Pronto! Pode fechar esta aba e voltar ao terminal.", e o terminal mostra `TikTok conectado: conta politica`. O comando espera até 5 min. Para a conta seguinte, saia da anterior no tiktok.com, ou abra numa janela anônima o endereço que o terminal mostra. Repita para `tecnologia`, `jogos` e `bebes_gatos`.

Se o portal oferecer um ambiente de teste (Sandbox), dá para fazer o passo 6 antes da análise, com as 4 contas cadastradas nele como usuárias de teste e a client key e a client secret do próprio Sandbox.

**Rascunho até a auditoria.** Sem a auditoria, tudo o que o app posta direto fica privado ([Direct Post](https://developers.tiktok.com/doc/content-posting-api-reference-direct-post)). Por isso os 4 canais vêm com `tiktok_modo: rascunho`: o vídeo vai para a caixa de entrada do app do TikTok, e você publica pelo celular, colando a legenda com os créditos, a mesma das outras redes: o texto da faixa, `Créditos: @autor (link)` e as hashtags do canal. Não deu para confirmar se a caixa de entrada também fica limitada antes da auditoria: se os rascunhos não chegarem, poste à mão. O TikTok também limita os rascunhos pendentes (a documentação dele fala em 5 em 24 h); quando ele recusa, a conta espera 1 h e tenta de novo. Publique os rascunhos com frequência. Depois da auditoria, troque para `tiktok_modo: publicar` nos YAMLs de `canais/` e reinicie a plataforma.

**Tokens.** O token de acesso dura 24 h, e o Canal Dark o renova sozinho com o token de renovação, que vale por muito mais tempo, sempre que faltam menos de 30 min para ele vencer. Se o TikTok recusar o token como inválido, o Canal Dark o renova uma vez e repete o pedido antes de dar a conta como expirada. Se um dia a renovação falhar, a conta aparece como "expirada" no quadro "Contas": rode `canaldark auth tiktok` de novo para ela (o quadro mostra o comando; troque o … pela client key) e clique em **Tentar de novo** na linha dela (reiniciar a plataforma também serve).

## 7. Pexels e Pixabay

As duas chaves são grátis e servem para as fontes `pexels` e `pixabay`, que vêm no canal `bebes_gatos`.

1. **(termos)** Pexels: crie uma conta no Pexels e peça a chave grátis pela página da API (https://pexels.com/api/documentation/). O limite grátis, de 200 pedidos por hora e 20.000 por mês, fica bem acima do que a captação usa.
2. **(termos)** Pixabay: crie uma conta no site do Pixabay. Com você logado, a chave aparece na documentação da API (https://pixabay.com/api/docs/), no parâmetro `key`.
3. Guarde as duas no chaveiro. Cada comando pede a chave sem mostrar na tela:
   ```bash
   canaldark auth pexels
   canaldark auth pixabay
   ```
   A plataforma usa a chave na próxima captação, sem reiniciar. Se as variáveis `PEXELS_API_KEY` ou `PIXABAY_API_KEY` existirem, elas valem no lugar do chaveiro.

O crédito do autor (ex.: "Ana · Pexels") vai na legenda de cada vídeo, com o link do original.

## 8. Clipes dos memes

1. Recorte um trecho limpo de cada meme e salve na pasta do v2 como `memes/shrek.mp4` e `memes/dicaprio.mp4`. O passo a passo está em [memes/LEIAME.md](../memes/LEIAME.md).
2. Não precisa reiniciar: o próximo vídeo editado já pode usar os estilos `meme_shrek` e `meme_dicaprio`.

## 9. Pronto quando

- [ ] A conta Google nova tem os 4 canais do YouTube.
- [ ] O seu perfil real administra as 4 Páginas, e cada uma tem a sua conta profissional do Instagram ligada.
- [ ] As 4 contas do TikTok existem, e o app foi enviado para análise.
- [ ] `rclone about gdrive:` mostra o total, o usado e o livre, e `plataforma.yaml` está com `tipo: rclone`.
- [ ] No quadro "Contas" da aba Publicação, todas as contas aparecem como "conectada".
- [ ] O log da captação de `bebes_gatos` não avisa mais "chave do Pexels não configurada" nem "chave do Pixabay não configurada".
- [ ] Os estilos de meme não aparecem mais como "(indisponível)" no menu de estilo da aba Edição.
- [ ] 1 vídeo de teste saiu em cada rede e aparece numa janela anônima.
