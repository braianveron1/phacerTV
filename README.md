# PhacerTV

- `public/index.html`: la web (Vercel)
- `servidor.py`: proxy y FFmpeg (Render)

## 1. GitHub
Creá un repositorio **privado** y subí el contenido de esta carpeta (no la carpeta en sí).

## 2. Render (backend)
Si ya tenés el servicio `testing1-a9kq`, conectalo a este repo:

- Runtime: Python 3
- Build Command: `pip install -r requirements.txt`
- Start Command: `python servidor.py`

Si creás uno nuevo (New > Blueprint usa `render.yaml`), la URL cambia: actualizala en
`public/index.html`, en `<meta name="phacer-backend">`, y en la app Android hay que recompilar.

Los runtimes nativos de Render ya incluyen FFmpeg.

## 3. Vercel (web)
Add New > Project > importá el repo > Deploy. La configuración sale de `vercel.json`.

## 4. Conectarlos
En Render > Environment agregá la variable con tu URL de Vercel, sin barra final:

    ALLOWED_ORIGINS=https://tu-proyecto.vercel.app

Guardá y esperá el redeploy. Usá la URL de producción: las de preview no están autorizadas.

## Comprobar
- `https://TU-BACKEND.onrender.com/status` debe mostrar `"ok": true` y `"ffmpeg": true`.
- Abrí la URL de Vercel, cargá una lista y probá un canal.

## En tu PC
    python servidor.py          # solo esta PC
    python servidor.py --lan    # también TV y celular de tu red

## Variables opcionales
- `MAX_TRANSCODES` (por defecto 1): conversiones FFmpeg simultáneas.
- `PUBLIC_HOSTS`: dominios propios, si no usás el de Render.

## A tener en cuenta
- El proxy queda en internet: el control por dominio frena a otras webs, pero no a alguien
  que arme las peticiones a mano. No compartas la URL.
- El plan gratis de Render se duerme y tiene poca CPU: convertir video con FFmpeg
  probablemente vaya entrecortado.
