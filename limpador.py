#!/usr/bin/env python3
import argparse, json, os, re, shutil, struct, subprocess, tempfile, threading, uuid, zlib, secrets, warnings, zipfile
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, quote, urlsplit

ROOT = Path(os.environ.get('MBIZ_LIMPEZA_HOME', Path.home() / '.local/share/mbiz-limpador')).resolve()
IN = ROOT / 'entrada'
OUT = ROOT / 'limpos'
TMP = ROOT / 'temporarios'
EXT = {'.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.png': 'image/png', '.mp4': 'video/mp4'}
MAX = 512 * 1024 * 1024
RESERVE = 128 * 1024 * 1024
MAXPHOTO = 32 * 1024 * 1024
TOKEN = secrets.token_urlsafe(32)
LOCK = threading.Lock()
PNG = b'\x89PNG\r\n\x1a\n'

def setup():
    os.umask(0o077)
    for p in (ROOT, IN, OUT, TMP):
        if p.is_symlink(): raise SystemExit('Pasta de trabalho não pode ser um link simbólico.')
        p.mkdir(mode=0o700, parents=True, exist_ok=True)
        p.chmod(0o700)

def run(args, timeout=300):
    return subprocess.run(args, stdin=subprocess.DEVNULL, check=True, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, timeout=timeout).stdout

def orientation(src, kind):
    from PIL import Image
    Image.MAX_IMAGE_PIXELS = 32_000_000
    with warnings.catch_warnings():
        warnings.simplefilter('error', Image.DecompressionBombWarning)
        with Image.open(src) as im:
            if im.format != kind: raise ValueError('O conteúdo não corresponde à extensão.')
            im.verify()
        # PNG getexif may load the image; verify requires a freshly opened file.
        with Image.open(src) as im:
            o = im.getexif().get(274, 1)
    return o if isinstance(o, int) and 2 <= o <= 8 else 1

def tiff(ori):
    return b'MM\x00*\x00\x00\x00\x08' + struct.pack('>HHHIHHI', 1, 274, 3, 1, ori, 0, 0)

def jpg_clean(buf, ori):
    if not buf.startswith(b'\xff\xd8'): raise ValueError('JPEG inválido.')
    out = bytearray(buf[:2])
    if ori != 1:
        v = b'Exif\x00\x00' + tiff(ori)
        out += b'\xff\xe1' + struct.pack('>H', len(v) + 2) + v
    i = 2
    removed = set()
    while i < len(buf):
        j = i
        if buf[j] != 255: break
        while j < len(buf) and buf[j] == 255: j += 1
        if j >= len(buf): break
        marker = buf[j]
        if marker == 0xd9: return bytes(out + b'\xff\xd9'), sorted(removed)
        if j+3 > len(buf): break
        n = struct.unpack_from('>H', buf, j+1)[0]
        end = j+1+n
        if n < 2 or end > len(buf): break
        v = buf[j+3:end]
        if marker == 0xfe or (0xe0 <= marker <= 0xef):
            keep = ((marker == 0xe0 and v.startswith(b'JFIF\x00')) or
                    (marker == 0xe2 and v.startswith(b'ICC_PROFILE\x00')) or
                    (marker == 0xee and v.startswith(b'Adobe')))
            if keep:
                if marker == 0xe0:
                    if len(v) < 14: raise ValueError('Cabeçalho JPEG inválido.')
                    # Sem miniatura embutida (mantém densidade e versão).
                    v = v[:12] + bytes(2)
                    out += b'\xff\xe0' + struct.pack('>H', len(v)+2) + v
                elif marker == 0xee:
                    out += buf[i:end] if len(v) == 12 else b'\xff\xee\x00\x0e' + v[:12]
                else:
                    out += buf[i:end]
            else:
                removed.add({0xe1:'EXIF/XMP',0xed:'IPTC/Photoshop',0xfe:'Comentários'}.get(marker,'Blocos auxiliares JPEG'))
        else:
            out += buf[i:end]
        i = end
        if marker == 0xda:
            while True:
                k = buf.find(b'\xff', i)
                if k < 0: raise ValueError('JPEG incompleto.')
                j = k+1
                while j < len(buf) and buf[j] == 255: j += 1
                if j >= len(buf): raise ValueError('JPEG incompleto.')
                if buf[j] == 0 or 0xd0 <= buf[j] <= 0xd7:
                    out += buf[i:j+1]
                    i = j+1
                else:
                    out += buf[i:k]
                    i = k
                    break
    raise ValueError('JPEG sem fim válido.')

def png_clean(buf, ori):
    if not buf.startswith(PNG): raise ValueError('PNG inválido.')
    out = bytearray(PNG)
    i = 8
    removed = set()
    # Cor, transparência e quadros APNG; sem campos de texto ou EXIF original.
    keep = {b'IHDR', b'PLTE', b'IDAT', b'IEND', b'tRNS', b'gAMA', b'cHRM', b'sRGB',
            b'iCCP', b'sBIT', b'pHYs', b'bKGD', b'acTL', b'fcTL', b'fdAT', b'cICP', b'mDCV', b'cLLI'}
    while i+12 <= len(buf):
        n = struct.unpack_from('>I',buf,i)[0]
        end = i + 12 + n
        kind = buf[i+4:i+8]
        if end > len(buf): break
        if (zlib.crc32(buf[i+4:end-4]) & 0xffffffff) != struct.unpack_from('>I',buf,end-4)[0]:
            raise ValueError('PNG corrompido.')
        if kind not in keep and not (kind[0] & 32): raise ValueError('PNG tem um bloco obrigatório não reconhecido.')
        if kind in keep: out += buf[i:end]
        else: removed.add(kind.decode('ascii', errors='replace'))
        if kind == b'IHDR' and ori != 1:
            v = b'eXIf' + tiff(ori)
            out += struct.pack('>I',len(v)-4) + v + struct.pack('>I',zlib.crc32(v)&0xffffffff)
        if kind == b'IEND': return bytes(out), sorted(removed)
        i = end
    raise ValueError('PNG sem fim válido.')

def info_mp4(p):
    return json.loads(run(['ffprobe', '-v','error','-protocol_whitelist','file','-f','mov',
                           '-show_format','-show_streams','-show_chapters','-of','json',str(p)]))
def tag_names(info):
    tags = set(info.get('format',{}).get('tags',{}))
    for s in info.get('streams',[]): tags.update(s.get('tags',{}))
    return tags
def signature(s):
    return (s.get('codec_type'),s.get('codec_name'),s.get('width'),s.get('height'),
            s.get('channels'), s.get('sample_rate'),
            tuple(x.get('rotation') for x in s.get('side_data_list',[]) if 'rotation' in x))
def video(src, dst):
    first = info_mp4(src)
    streams = first.get('streams',[])
    playable = [s for s in streams if s.get('codec_type') in ('video','audio','subtitle')]
    if not any(s.get('codec_type')=='video' and not s.get('disposition',{}).get('attached_pic')
               for s in playable): raise ValueError('O arquivo não contém vídeo MP4 reconhecido.')
    if len(streams) != len(playable) or any(s.get('disposition',{}).get('attached_pic') for s in playable):
        raise ValueError('MP4 com capa ou faixa extra: mantido intacto para revisão.')
    # Ignora capítulos incorporados como metadados. Nenhuma recompressão de trilhas.
    run(['ffmpeg','-nostdin','-v','error','-y','-protocol_whitelist','file','-f','mov','-i',str(src),
         '-map','0','-map_metadata','-1','-map_metadata:s','-1','-map_chapters','-1',
         '-c','copy','-movflags','+faststart','-threads','1',str(dst)], timeout=900)
    last = info_mp4(dst)
    if list(map(signature,playable)) != list(map(signature,last.get('streams',[]))):
        raise ValueError('As faixas ou a rotação mudaram. Cópia descartada.')
    before, after = tag_names(first), tag_names(last)
    private = ('location','gps','author','artist','comment','description','creation_time','copyright','title','make','model','serial','date')
    if any(k in before and any(x in k.lower() for x in private) for k in after):
        raise ValueError('Ainda existem tags pessoais conhecidas. Cópia descartada.')
    return sorted(before-after)

BATCH_ID = re.compile(r'[a-f0-9]{32}')
MEDIA_NAME = re.compile(r'metadados ([1-9][0-9]{0,8})[.](jpg|jpeg|png|mp4)')

def batch_dir(value):
    if not BATCH_ID.fullmatch(value): raise ValueError('Lote inválido.')
    target = OUT / value
    if target.is_symlink(): raise ValueError('Pasta de lote inválida.')
    return target

def batch_copies(target):
    if not target.is_dir(): return []
    files = []
    for p in target.iterdir():
        match = MEDIA_NAME.fullmatch(p.name)
        if match and not p.is_symlink() and p.is_file():
            files.append((int(match[1]), p))
    return sorted(files)

def clean(src, name, lote):
    suffix = Path(name).suffix.lower()
    if suffix not in EXT: raise ValueError('Aceitamos JPG, PNG e MP4.')
    size = src.stat().st_size
    if not 0 < size <= (MAX if suffix == '.mp4' else MAXPHOTO): raise ValueError('Arquivo vazio ou acima do limite.')
    if shutil.disk_usage(TMP).free < size + RESERVE: raise ValueError('Espaço insuficiente. Exclua cópias antigas pela pasta limpos.')
    target = batch_dir(lote)
    target.mkdir(mode=0o700, exist_ok=True)
    num = max((i for i, _ in batch_copies(target)), default=0) + 1
    final = target / ('metadados ' + str(num) + suffix)
    with tempfile.TemporaryDirectory(dir=TMP) as td:
        dst = Path(td)/('saida'+suffix)
        if suffix == '.mp4':
            removed = video(src,dst)
        else:
            kind = 'PNG' if suffix == '.png' else 'JPEG'
            ori = orientation(src,kind)
            data, removed = (png_clean if kind=='PNG' else jpg_clean)(src.read_bytes(),ori)
            dst.write_bytes(data)
            if orientation(dst,kind) != ori: raise ValueError('A orientação mudou. Cópia descartada.')
        os.replace(dst, final)
    return {'arquivo':name,'copia':final.name,'lote':lote,'removidos':removed,'bytes':final.stat().st_size}

def describe(e):
    if isinstance(e, subprocess.CalledProcessError):
        s = e.stderr.decode('utf-8',errors='replace')
        if 'shared libraries' in s or 'libx264' in s: return 'FFmpeg ou FFprobe com biblioteca faltando (ex.: libx264). Rode --verificar no Ubuntu.'
        return 'O FFmpeg não conseguiu ler ou copiar este MP4. Original preservado.'
    if isinstance(e, subprocess.TimeoutExpired): return 'Tempo limite atingido; original preservado.'
    if isinstance(e, FileNotFoundError): return 'Dependência ou arquivo não encontrado. Rode --verificar.'
    if isinstance(e, ModuleNotFoundError): return 'Pillow não instalado. No Ubuntu, use sudo apt install python3-pil.'
    if isinstance(e, ValueError): return str(e)
    return 'Arquivo ilegível ou erro de gravação. Original preservado.'

def batch():
    results, lote = [], uuid.uuid4().hex
    for p in sorted(IN.iterdir()):
        if p.is_symlink() or not p.is_file(): continue
        try: results.append(clean(p,p.name,lote))
        except Exception as e: results.append({'arquivo':p.name,'erro':describe(e)})
    return results

def deps():
    ret = {}
    try:
        from PIL import __version__
        ret['Pillow'] = __version__
    except ImportError:
        ret['Pillow'] = 'ERRO: instale python3-pil'
    for bin in ('ffmpeg','ffprobe'):
        try: ret[bin] = run([bin,'-version'],5).decode().splitlines()[0]
        except Exception as e: ret[bin] = 'ERRO: '+describe(e)
    return ret

class Handler(BaseHTTPRequestHandler):
    server_version = 'MbiZ'
    def log_message(self,*a): return
    def allowed(self):
        port=self.server.server_port
        return self.headers.get('Host') in ('127.0.0.1:'+str(port),'localhost:'+str(port))
    def head(self,status,mime,size,disposition=None):
        self.send_response(status)
        for k,v in {'Content-Type':mime,'Cache-Control':'no-store',
                    'X-Content-Type-Options':'nosniff','Referrer-Policy':'no-referrer',
                    'Content-Security-Policy':"default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'"}.items():
            self.send_header(k,v)
        if size is not None: self.send_header('Content-Length',str(size))
        if disposition: self.send_header('Content-Disposition',disposition)
        self.end_headers()
    def respond(self, body, status=200, mime='application/json; charset=utf-8'):
        if not isinstance(body,bytes): body = json.dumps(body,ensure_ascii=False).encode()
        self.head(status,mime,len(body)); self.wfile.write(body)
    def do_GET(self):
        if not self.allowed(): return self.respond({'erro':'Use 127.0.0.1.'},403)
        p = urlsplit(self.path).path
        if p=='/': return self.respond(Path(__file__).with_name('painel.html').read_text(encoding='utf-8').replace('__TOKEN__',TOKEN).encode(),mime='text/html; charset=utf-8')
        if p=='/status': return self.respond(deps())
        if p.startswith('/lote/'):
            lote = p[len('/lote/'):]
            try: copies = batch_copies(batch_dir(lote))
            except ValueError: return self.respond({'erro':'Lote inválido.'},400)
            if not copies: return self.respond({'erro':'Lote não encontrado.'},404)
            self.head(200,'application/zip',None,'attachment; filename="metadados-lote.zip"')
            try:
                with zipfile.ZipFile(self.wfile,'w',compression=zipfile.ZIP_STORED,allowZip64=True) as z:
                    for _, target in copies:
                        z.write(target, arcname=target.name)
            except (BrokenPipeError,ConnectionResetError,FileNotFoundError): pass
            return
        if p.startswith('/baixar/'):
            parts = unquote(p[len('/baixar/'):]).split('/')
            name = parts[-1]
            if len(parts)==2 and MEDIA_NAME.fullmatch(name):
                try: target = batch_dir(parts[0])/name
                except ValueError: return self.respond({'erro':'Lote inválido.'},400)
            elif len(parts)==1 and name not in ('','.','..') and len(name)<=130:
                target = OUT/name
            else: return self.respond({'erro':'Arquivo inválido.'},400)
            if target.is_symlink() or not target.is_file(): return self.respond({'erro':'Arquivo não encontrado.'},404)
            with target.open('rb') as fh:
                self.head(200,'application/octet-stream',os.fstat(fh.fileno()).st_size,"attachment; filename*=UTF-8''"+quote(name))
                shutil.copyfileobj(fh,self.wfile,length=1024*1024)
            return
        return self.respond({'erro':'Não encontrado.'},404)
    def do_POST(self):
        if not self.allowed() or not secrets.compare_digest(self.headers.get('X-MBiz',''),TOKEN):
            return self.respond({'erro':'Acesso negado.'},403)
        if self.path not in ('/limpar','/pasta'): return self.respond({'erro':'Não encontrado.'},404)
        if not LOCK.acquire(blocking=False): return self.respond({'erro':'Já há uma limpeza em andamento.'},409)
        try:
            if self.path=='/pasta': return self.respond({'resultados':batch()})
            lote = self.headers.get('X-Lote','') or uuid.uuid4().hex
            batch_dir(lote)
            name=unquote(self.headers.get('X-Nome',''))
            suffix=Path(name).suffix.lower()
            n=int(self.headers.get('Content-Length','0'))
            if not name or len(name)>255 or name!=Path(name).name or suffix not in EXT:
                return self.respond({'erro':'Nome ou formato inválido.'},400)
            if not 0 < n <= (MAX if suffix=='.mp4' else MAXPHOTO): return self.respond({'erro':'Arquivo vazio ou acima do limite.'},413)
            if shutil.disk_usage(TMP).free < n*2+RESERVE: return self.respond({'erro':'Espaço insuficiente para processar este arquivo.'},507)
            self.connection.settimeout(60)
            with tempfile.TemporaryDirectory(dir=TMP) as td:
                src=Path(td)/('entrada'+suffix)
                with src.open('wb') as fh:
                    remaining=n
                    while remaining:
                        blob=self.rfile.read(min(1024*1024,remaining))
                        if not blob: raise ValueError('Envio interrompido.')
                        fh.write(blob); remaining-=len(blob)
                result=clean(src,name,lote)
            return self.respond(result)
        except (BrokenPipeError,ConnectionResetError): return
        except Exception as e: return self.respond({'erro':describe(e)},422)
        finally: LOCK.release()

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument('--porta',type=int,default=8765)
    ap.add_argument('--pasta',action='store_true'); ap.add_argument('--verificar',action='store_true')
    args=ap.parse_args()
    setup()
    if args.verificar:
        d=deps(); print(json.dumps(d,ensure_ascii=False,indent=2)); raise SystemExit(int(any(v.startswith('ERRO') for v in d.values())))
    if args.pasta: print(json.dumps(batch(),ensure_ascii=False,indent=2)); return
    server=ThreadingHTTPServer(('127.0.0.1',args.porta),Handler)
    print('Limpador MbiZ: http://127.0.0.1:'+str(server.server_port), flush=True)
    try: server.serve_forever()
    except KeyboardInterrupt: pass
    finally: server.server_close()

if __name__=='__main__': main()
