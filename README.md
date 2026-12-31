# ochat-web — Interfaz web en contenedor para Ollama local (LAN 10.11.1.0/24)

Aplicación web ultraliviana (Python 3 librería estándar + SQLite + HTML/CSS/JS puro, sin dependencias externas ni internet) para chatear con tu servidor **Ollama local** desde cualquier navegador de tu red `10.11.1.0/24`.

## 1. Requisitos en tu Fedora

- Tener **Ollama** ejecutándose localmente (`http://127.0.0.1:11434`).
- Tener **Podman** (preinstalado en Fedora) o **Docker**.

## 2. Levantar el contenedor

Entra en la carpeta `ollama-webchat` y ejecuta **una** de las dos opciones:

### Opción A — Con Podman (recomendado en Fedora)

```bash
podman build -t ochat-web .
podman run -d \
  --name ochat-web \
  --restart unless-stopped \
  --network host \
  -e PORT=8080 \
  -e OLLAMA_HOST=http://127.0.0.1:11434 \
  -e ALLOWED_CIDRS=10.11.1.0/24,127.0.0.0/8,::1/128 \
  -v ochat_data:/data \
  ochat-web
```

*(Si tienes `podman-compose` instalado, también sirve simplemente `podman compose up -d --build`.)*

### Opción B — Con Docker

```bash
docker compose up -d --build
```

## 3. Abrir el puerto en el firewall de Fedora solo para `10.11.1.0/24`

Para que otros equipos (celulares, laptops, PCs) de tu red `10.11.1.0/24` puedan entrar sin abrir el puerto al resto del mundo:

```bash
sudo firewall-cmd --permanent --add-rich-rule='rule family="ipv4" source address="10.11.1.0/24" port protocol="tcp" port="8080" accept'
sudo firewall-cmd --reload
```

## 4. Abrir en el navegador

1. Mira la IP de tu máquina Fedora en la red `10.11.1.0/24`:
   ```bash
   ip -4 addr show | grep 10.11.1.
   ```
   (Por ejemplo, `10.11.1.50`.)
2. Desde cualquier navegador en tu red local abre:
   ```
   http://10.11.1.50:8080
   ```
   *(Desde la misma máquina Fedora también puedes entrar a `http://127.0.0.1:8080`.)*

## Variables de entorno

| Variable | Valor por defecto | Descripción |
| --- | --- | --- |
| `PORT` | `8080` | Puerto HTTP donde escucha la interfaz web |
| `OLLAMA_HOST` | `http://127.0.0.1:11434` | URL de tu servidor Ollama |
| `ALLOWED_CIDRS` | `10.11.1.0/24,127.0.0.0/8,::1/128` | Subredes autorizadas (devuelve HTTP `403` al resto) |
| `OCHAT_MODEL` | *(vacío = primero de `/api/tags`)* | Modelo por defecto al crear una nueva sesión |

## Comandos útiles

- Ver logs: `podman logs -f ochat-web` (o `docker logs -f ochat-web`)
- Reiniciar: `podman restart ochat-web`
- Detener y eliminar contenedor (sin perder el historial SQLite): `podman rm -f ochat-web`
