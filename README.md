# Baixador do YouTube

Baixa vídeos e playlists do YouTube em **MP3** (320, 256, 192, 128 ou 64 kbps) ou em **MP4** (de 144p até 4K, conforme o vídeo).

## Como usar

1. Dê dois cliques no atalho **Baixador do YouTube** da área de trabalho (ou em **`iniciar.bat`**). O navegador abre sozinho com a interface.
2. Cole o link de um vídeo ou de uma playlist. A busca começa sozinha. Dá para colar com **Ctrl+V** em qualquer lugar da janela, sem clicar no campo.
3. Escolha **MP3** ou **MP4**, depois a qualidade, e clique em **Baixar**.
4. Os arquivos vão para `Downloads\YouTube`. Use **Alterar** no topo da página para escolher outra pasta.

Deixe a janela preta aberta enquanto usa o programa. Para encerrar, feche essa janela.

O atalho usa o ícone `baixador.ico` desta pasta e pode ser fixado na barra de tarefas ou no menu Iniciar (clique com o botão direito no atalho). Se mover a pasta do programa, apague o atalho e crie outro apontando para o novo lugar.

## Vários vídeos de uma vez

- **Arquivo .txt:** clique em **Importar lista de links (.txt)** ou arraste o arquivo para a página. Coloque um link por linha. Linhas vazias, linhas começando com `#` e textos sem link são ignorados.
- **Vários links colados:** colar vários links no campo de busca também cria uma lista.
- **Formatos aceitos:** `youtube.com/watch?v=…`, `youtu.be/…`, `/shorts/…`, IDs soltos (`jNQXAC9IVRw`) e links de playlist. As playlists são abertas e cada vídeo entra na lista.
- **Repetidos:** vídeos repetidos são removidos automaticamente.
- **Indisponíveis:** vídeos privados ou removidos aparecem desmarcados, com o motivo.

## Playlists

- **Seleção:** ao abrir uma playlist, todos os vídeos vêm marcados. Clique em **Baixar** para levar a playlist inteira, ou desmarque os que não quiser.
- **Marcar vários de uma vez:** use **Selecionar todos**, o filtro por título ou canal, e **Shift + clique** para marcar um intervalo.
- **Vídeo aberto dentro de uma playlist** (link com `&list=`): o programa avisa e oferece **Ver a playlist completa**.
- **Subpasta:** a opção **Salvar numa subpasta** guarda os arquivos numa pasta com o nome da playlist. Ela vem marcada para playlists, e o nome pode ser editado.

Na lista de downloads, **Cancelar todos** e **Repetir falhas** agem sobre a fila inteira.

## Downloads ao mesmo tempo

Por padrão, 2 arquivos são baixados ao mesmo tempo e os outros esperam na fila. Para mudar, use **Ao mesmo tempo** ao lado do título **Downloads** (de 1 a 10). A mudança vale na hora, inclusive para a fila que já está rodando, e fica salva para as próximas vezes.

- **Aumentar** inicia logo os próximos da fila.
- **Diminuir** deixa terminar os downloads que já começaram e só segura os seguintes.
- **Acima de 4:** o YouTube pode recusar alguns downloads (erro 403) e o computador fica mais lento. Se isso acontecer, volte para 2 ou 3 e clique em **Repetir falhas**.

## O que já vem pronto

- O MP3 sai com título, artista e capa embutidos.
- O MP4 prefere H.264 + AAC, que toca em qualquer aparelho. Em 1440p e 4K o YouTube só oferece VP9 ou AV1.
- Em playlists, quando um vídeo não tem a resolução escolhida, ele é baixado na maior resolução abaixo dela.
- O yt-dlp é atualizado a cada abertura, porque o YouTube muda com frequência.

## Requisitos

- Python 3.10 ou mais novo
- FFmpeg (`winget install Gyan.FFmpeg`): converte para MP3 e junta vídeo com áudio
- Node.js ou Deno (`winget install OpenJS.NodeJS.LTS`): o YouTube exige um deles para liberar os formatos

Na primeira execução, o `iniciar.bat` cria o ambiente `.venv` e instala as dependências.

## Problemas comuns

| Mensagem | O que fazer |
|---|---|
| Erro 403 / verificação anti-robô | Feche e reabra o `iniciar.bat` para atualizar o yt-dlp. Se continuar, espere alguns minutos. |
| Restrição de idade / só para membros | Esses vídeos exigem login no YouTube e não são suportados. |
| FFmpeg não encontrado | `winget install Gyan.FFmpeg` e reabra o programa. |
| O Windows bloqueou a gravação nesta pasta | É o **Acesso controlado a pastas** (proteção contra ransomware), que protege Documentos, Imagens, Vídeos, Música e Área de Trabalho. Escolha outra pasta (ex.: Downloads) ou autorize o `python.exe` em *Segurança do Windows › Proteção contra vírus e ameaças › Gerenciar a proteção contra ransomware › Permitir um aplicativo pelo Acesso controlado a pastas*. |

Use apenas com conteúdo que você tem direito de baixar.
