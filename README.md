# Raveendra Reddy V. | Products

Live site: https://raveendrareddyvallapureddy-bit.github.io/Product-Portfolio/

Product pages and portfolio of Raveendra Reddy V., product manager in lending technology.

| Page | What it is |
| --- | --- |
| `/` | Home: the five products, work from my day job, about and contact |
| `/bankvision/` | BankVision AI: face checks for JLG and SHG lending, with a demo that runs in the visitor's browser |
| `/reguradar/` | ReguRadar India: RBI instructions answered as on a date, with a worked example on digital lending |
| `/ai-los/` | AI LOS: every loan product as a configuration of one nine-stage flow, with a working composer |
| `/traincast/` | TrainCast Studio: screen recordings to training videos in six languages |
| `/one-go/` | One-Go Product OS: from the meeting to the audit trail, on a laptop or inside a bank |

The website is plain HTML, CSS and JavaScript with no build step. `apps/reguradar/` holds the ReguRadar India web app, which runs on Render from `render.yaml`; see its README.

The BankVision AI demo runs entirely in the visitor's browser with ONNX Runtime Web; photos are never uploaded. Open components: YuNet (MIT) and SFace (Apache-2.0) from OpenCV Zoo, ONNX Runtime Web (MIT); licence texts are in `bankvision/licenses/`. The model is under evaluation and not approved for lending decisions. Sample photos show synthetic people.

The regulatory example on the ReguRadar page is simplified from RBI's published instructions and is not legal advice.

© 2026 Raveendra Reddy V.
