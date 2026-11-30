# templates_packs

把模板包放在这里，mgvideo templates list 就会加载。

一个包 = 一个文件夹：

    your-pack-name/
      manifest.json   { "name": "your-pack-name", "version": "1.0.0", "description": "..." }
      render.py       def render(img, sc, p, ctx): ...
      preview.png     可选

目录名必须与 manifest 里的 name 一致。样板见 `examples/packs/wave`。
仓库外也可以放，用 `MG_TEMPLATE_PATH` 指过去（多个用系统路径分隔符）。
