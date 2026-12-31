# ochat-web — Interfaz web en contenedor para Ollama local (LAN)

Aplicación web ultraliviana (Python 3 librería estándar + SQLite + HTML/CSS/JS puro, sin dependencias externas) para chatear con tu servidor **Ollama local** (y opcionalmente **Google Gemini API**) desde cualquier navegador de tu red local.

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
  -e BIND_HOST=127.0.0.1 \
  -e PORT=8080 \
  -e OLLAMA_HOST=http://127.0.0.1:11434 \
  -e ALLOWED_CIDRS=127.0.0.0/8,::1/128 \
  -v ochat_data:/data \
  ochat-web
```

*(Si tienes `podman-compose` instalado, también sirve `podman compose up -d --build`. Si no usas proxy inverso como Caddy, reemplaza `BIND_HOST` por `0.0.0.0` y agrega tu subred local en `ALLOWED_CIDRS`, por ejemplo `192.168.1.0/24,127.0.0.0/8,::1/128`.)*

### Opción B — Con Docker

```bash
docker compose up -d --build
```

## 3. Abrir el puerto en el firewall de Fedora solo para tu red local

Para que otros equipos de tu LAN puedan entrar sin abrir el puerto al resto del mundo (reemplaza `192.168.1.0/24` por tu subred local):

```bash
# Si usas Caddy por HTTPS (recomendado):
sudo firewall-cmd --permanent --add-rich-rule='rule family="ipv4" source address="192.168.1.0/24" port protocol="tcp" port="443" accept'
sudo firewall-cmd --reload
```

## 4. Abrir en el navegador

1. Mira la IP de tu máquina Fedora en tu red local:
   ```bash
   ip -4 addr show
   ```
   (Por ejemplo, `192.168.1.10`.)
2. Desde cualquier navegador en tu red local abre:
   ```
   https://<tu-hostname>/ochat/
   ```
   *(O `http://192.168.1.10:8080` si no usas proxy HTTPS.)*

## Variables de entorno

| Variable | Valor por defecto | Descripción |
| --- | --- | --- |
| `BIND_HOST` | `127.0.0.1` | Dirección donde escucha la app (`127.0.0.1` detrás de Caddy) |
| `PORT` | `8080` | Puerto HTTP donde escucha la interfaz web |
| `OLLAMA_HOST` | `http://127.0.0.1:11434` | URL de tu servidor Ollama |
| `ALLOWED_CIDRS` | `127.0.0.0/8,::1/128` | Subredes autorizadas (devuelve HTTP `403` al resto) |
| `OCHAT_MODEL` | *(vacío = primero de `/api/tags`)* | Modelo por defecto al crear una nueva sesión |
| `COOKIE_SECURE` | *(automático con `X-Forwarded-Proto: https`)* | Fuerza el flag `Secure` en cookies (`1` para activarlo) |
| `GEMINI_API_KEY` | *(vacío = desactivado)* | Clave opcional de Google AI Studio para habilitar Gemini |

## Comandos útiles

- Ver logs: `podman logs -f ochat-web` (o `docker logs -f ochat-web`)
- Reiniciar: `podman restart ochat-web`
- Detener y eliminar contenedor (sin perder el historial SQLite): `podman rm -f ochat-web`
