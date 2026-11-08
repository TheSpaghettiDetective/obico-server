---
title: Running Obico Server with Nvidia GPU acceleration
---

:::tip
This is only available on Linux based host machines.
:::

## Additional drivers {#additional-drivers}

In addition to the steps in [the basic installation steps](../install.md), you will need to:

- [CUDA driver](https://docs.nvidia.com/cuda/cuda-installation-guide-linux/index.html) on your server. This driver may be already available on platforms such as JetPack 4.6.1 or higher.
- [nvidia-docker](https://github.com/NVIDIA/nvidia-docker). This driver may be already available on platforms such as JetPack 4.6.1 or higher.

## Make GPU available for the `ml_api` container {#make-gpu-available-for-the-ml_api-container}

You will need to create or update `docker-compose.override.yml` directly in `obico-server` folder to make GPU available for the `ml_api` container.

This section will only list a few common situations. If your situation is different, please join [the Obico discord server](https://obico.io/discord/) to figure out what will work for you, and hopefully contribute it back to this document afterward.

### For Debian-based PC with an NVidia GPU {#for-debian-based-pc-with-an-nvidia-gpu}

```yml title="docker-compose.override.yml"
version: '2.4'

services:
  ml_api:
    # enables GPU access for container
    deploy:
      resources:
        reservations:
          devices:
            - driver: nvidia
              count: 1
              capabilities: [gpu]
```

### For JetPack based SBCs {#for-jetpack-based-sbcs}

```yml title="docker-compose.override.yml"
version: '2.4'

services:
  ml_api:
    runtime: nvidia
```

:::tip
On a Jetson you do not have to write this by hand. `scripts/install_on_jetson_jp4_jp5.sh` and `scripts/install_on_jetson_jp6.sh` write it for you, along with the `ml_api` build argument that selects the base image your JetPack release can run. See [the Jetson guide](../platform-specific/jetson_guide.md).
:::

:::caution
The `ml_api` image is built on an L4T base, and an L4T container only runs on the BSP it was built for. A JetPack 6 board needs the `-jp6` base, which the JetPack 6 installer selects with `IMAGE_TAG_SUFFIX=-jp6`; the default base is a JetPack 4.6 rootfs. Getting this wrong produces an image that builds and starts, then fails to load the model.
:::

:::tip
Don't forget to restart the docker cluster by running `docker compose down && docker-compose up -d`.
:::

## Determine if GPU is being used {#determine-if-gpu-is-being-used}

The best way to determine if GPU is being used is by checking the `ml_api` container log:

```
cd obico-server
docker compose logs ml_api
```

If you see:

```
...
obico-server-ml_api-1  | ----- Trying to load weights: /model_cache/ml_api/darknet/model-weights.darknet - use_gpu = True -----
...
Succeeded!
...
```

Then your self-hosted Obico Server is using your GPU.

If, instead, you see:

```
...
obico-server-ml_api-1  | ----- Trying to load weights: /model_cache/ml_api/darknet/model-weights.darknet - use_gpu = True -----
...
Failed! ... some reason why it failed ...
...
obico-server-ml_api-1  | ----- Trying to load weights: /model_cache/ml_api/darknet/model-weights.darknet - use_gpu = False -----
...
Succeeded!
...
```

Then somehow the Obico Server failed to load the GPU driver and hence fell back to using CPU.

## More details about the ML model and their supports of GPU {#more-details-about-the-ml-model-and-their-supports-of-gpu}

ML algorithms can be executed with different hardware and software options:

* x86_64 with CPU hardware without GPU, with `Darknet` or `ONNX` runtime.
* x86_64 with GPU (CUDA), with `Darknet` or `ONNX` runtime.
* x86_64 with Intel GPU (OpenVINO), with the [Intel GPU guide](intel-gpu.md).
* ARM with GPU (CUDA), i.e. `Nvidia Jetson` devices with `Darknet` or `ONNX` runtime.
* ARM without a GPU. The Helm chart's CPU image runs `ONNX` there; on Docker Compose the arm64 base carries darknet, which is tried first.
* Rockchip RK3588 boards, with the `RKNN` runtime on the NPU.

Darknet is written by Yolo2 author and you can find more details [here](https://github.com/AlexeyAB/darknet).
ONNX is Microsoft-powered set of libraries and standards to execute neural networks on a different hardware.
More details about ONNX can be found [here](https://onnxruntime.ai/).

Darknet is now stable implementation of TSD, while ONNX support is in beta stage now and may have some issues.

Docker Compose builds the `web` and `ml_api` images on your machine, but the
slow part is already done: `ml_api` starts from a prebuilt base on Docker Hub,
`thespaghettidetective/ml_api_base`, which ships darknet and the inference
runtimes already compiled — the part that would otherwise take hours. The
`web` image no longer starts from a base: it installs its Python 3.12 /
Django 5.2 dependencies directly in `backend/Dockerfile`. (Releases before
this change pulled them from `thespaghettidetective/web:base-<version>`,
including the bare `base` tag, which was never the same image as `base-1.18`;
the web base images are no longer consumed.) The ml_api base version is the
one pinned in `ml_api/Dockerfile`. The one base not published there is
the RK3588 variant, which has to be built once by hand — see the RK3588 note in
the repository README. Kubernetes users consume finished application images
from GHCR instead and build nothing.
