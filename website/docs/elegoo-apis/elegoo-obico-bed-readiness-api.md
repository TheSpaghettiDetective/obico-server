---
title: Elegoo-Obico Bed Readiness API
unlisted: true
---

The APIs documented on this page are designed for Elegoo partners to detect bed readiness using Obico's AI-powered bed readiness detection system. This system uses advanced AI model to detect debris, tools, and wires on the print bed within a specified region of interest.

A device may optionally upload a few photos of its empty print bed through [`POST /ent/partners/api/elegoo/bed_readiness_baseline/`](#post-entpartnersapielegoobed-readiness-baseline). Once the server has built a baseline from them, that device's detection requests are scored by a model set up for that device's own camera view and print bed. A device that has never uploaded baseline photos, or has deleted them, is served exactly as before. The detection request and response are the same in both cases.

:::info
The firmware should rely only on the endpoints, form parameters, status codes and the `score` field documented here. The `message` text is for people and may change. How the server builds and uses a baseline (how many photos it keeps, how long processing takes) is server-side behaviour and may also change without notice.
:::


## Authentication {#authentication}

Authentication is performed using device credentials passed as form data parameters:

- `serial_no`: The device serial number registered in the system
- `access_token`: The access token associated with the device

These credentials must be included in the POST request along with other parameters.

:::tip
Use the [Elegoo-Obico Access Token API](./elegoo-obico-access-token.md) to manage device credentials before using the bed readiness detection API.
:::

## Endpoint {#endpoint}

- `https://elegoo-app.obico.io/`. Production endpoint. Please use this endpoint unless instructed by the Obico team differently.
- `https://elegoo-app-stg.obico.io/`. Staging endpoint. Please don't use unless instructed by the Obico team.
- `https://elegoo-cn-app.elegoo.com.cn`. Production endpoint within China.
- `https://elegoo-cn-app-stg.elegoo.com.cn`. Staging endpoint within China.

## POST `/ent/partners/api/elegoo/bed_readiness/` {#post-entpartnersapielegoobed-readiness}

This request and its response are the same whether or not the device has a baseline. If the device has an active baseline, the photo is scored by the model set up for that device, inside the bed outline the server found in its baseline photos; `bed_polygon` is still required and tells the server where the bed roughly is, but it is no longer the exact region that is scored, and `sensitivity` is ignored. Otherwise the request is processed as it always has been.

### Request {#request}

This POST request should be sent as `multipart/form-data` format.

#### Form parameters {#form-parameters}

- `serial_no`: The device serial number. Required for authentication.
- `access_token`: The access token for the device. Required for authentication.
- `img`: Snapshot from the webcam for bed readiness detection. In JPEG format. Required.
- `bed_polygon`: JSON array of exactly 5 [x, y] coordinate pairs defining the bed region of interest. Required.
- `sensitivity`: Integer between 1-10 (default: 5). Higher values make the detection more sensitive to smaller debris. Optional.
  - **1-3**: Low sensitivity - only detects large, obvious debris
  - **4-6**: Medium sensitivity (default: 5) - balanced detection
  - **7-10**: High sensitivity - detects small debris and fine particles

### Response {#response}

#### Status code: `200` {#status-code-200}

API request was processed successfully.

#### Body {#body}

```
{
  "score": 0.15,
  "message": "Okay"
}
```

- `score`: A float between 0.0 and 1.0 representing the bed readiness score.
  - `0.0`: The model is highly confident there are **NO** foreign objects on the print bed that could obstruct printing.
  - `1.0`: The model is highly confident there are foreign objects on the print bed that could obstruct printing.
  - Values between 0.0 and 1.0 represent level of confidence.
- `message`: A string indicating the status of the detection. Always `"Okay"` for successful detection.

#### Status code: `400` {#status-code-400}

API request was NOT processed successfully due to validation errors or processing failures.

#### Body {#body-1}

```
{
  "score": null,
  "message": "Detailed error message"
}
```

Examples of error messages:
- `"Invalid JSON in bed_polygon parameter: {error details}"`
- `"Invalid parameter: bed_polygon must be a list of exactly 5 points"`
- `"Invalid parameter: Each polygon point must be [x, y]"`
- `"Invalid parameter: sensitivity must be between 1 and 10"`
- `"Failed to process request: {error details}"`

#### Status code: `401` {#status-code-401}

Authentication failed. This can occur when:
- Missing `serial_no` or `access_token`
- Invalid credentials or expired access token

#### Body {#body-2}

```
{
  "error": "serial_no and access_token are required"
}
```

or

```
{
  "error": "Invalid credentials"
}
```

**Note:** Expired access tokens will also return the "Invalid credentials" error message.

#### Status code: `422` {#status-code-422}

API request was NOT processed successfully due to missing required parameters or semantic validation errors.

#### Body {#body-3}

**Missing required parameters:**
```
{
  "score": null,
  "message": "Error message"
}
```

Examples of error messages:
- `"Missing 'img' file parameter"`
- `"Missing 'bed_polygon' parameter"`

**Platform not found (semantic validation error):**
```
{
  "score": null,
  "message": "Print bed is not found in the expected position."
}
```

This error occurs when the `bed_polygon` coordinates do not match the actual print bed position in the image. This may indicate:
- Incorrect `bed_polygon` coordinates
- The print bed is not visible in the image
- The image does not contain the expected print bed area

:::tip
For most use cases, sensitivity level 5 provides the best balance between accuracy and false positive reduction. Higher sensitivity may detect very small particles that don't actually affect print quality.
:::

## POST `/ent/partners/api/elegoo/bed_readiness_ref/` {#post-entpartnersapielegoobed-readiness-ref}

This endpoint establishes a reference image of the clean print bed. The server stores this reference and uses it in subsequent calls to [`/ent/partners/api/elegoo/bed_readiness/`](#post-entpartnersapielegoobed-readiness) to improve detection accuracy.

A device that uploads baseline photos through [`POST /ent/partners/api/elegoo/bed_readiness_baseline/`](#post-entpartnersapielegoobed-readiness-baseline) does not need this endpoint. The two are independent: this endpoint and its reference image are unchanged, and only affect devices without a baseline.

### Request {#request-ref}

This POST request should be sent as `multipart/form-data` format.

#### Form parameters {#form-parameters-ref}

- `serial_no`: The device serial number. Required for authentication.
- `access_token`: The access token for the device. Required for authentication.
- `img`: Snapshot from the webcam of the clean print bed. In JPEG format. Required.
- `bed_polygon`: JSON array of exactly 5 [x, y] coordinate pairs defining the bed region of interest. Required.
- `sensitivity`: Integer between 1-10 (default: 5). Higher values make the detection more sensitive to smaller debris. Optional.
  - **1-3**: Low sensitivity - only detects large, obvious debris
  - **4-6**: Medium sensitivity (default: 5) - balanced detection
  - **7-10**: High sensitivity - detects small debris and fine particles

### Response {#response-ref}

#### Status code: `200` {#status-code-ref-200}

Reference image was accepted and stored successfully. The response body is empty.

#### Status code: `400` {#status-code-ref-400}

API request was NOT processed successfully due to validation errors or processing failures.

#### Body {#body-ref-1}

```
{
  "score": null,
  "message": "Detailed error message"
}
```

Examples of error messages:
- `"Invalid JSON in bed_polygon parameter: {error details}"`
- `"Invalid parameter: bed_polygon must be a list of exactly 5 points"`
- `"Invalid parameter: Each polygon point must be [x, y]"`
- `"Invalid parameter: sensitivity must be between 1 and 10"`
- `"Failed to process request: {error details}"`

#### Status code: `401` {#status-code-ref-401}

Authentication failed. This can occur when:
- Missing `serial_no` or `access_token`
- Invalid credentials or expired access token

#### Body {#body-ref-2}

```
{
  "error": "serial_no and access_token are required"
}
```

or

```
{
  "error": "Invalid credentials"
}
```

**Note:** Expired access tokens will also return the "Invalid credentials" error message.

#### Status code: `422` {#status-code-ref-422}

API request was NOT processed successfully due to missing required parameters or semantic validation errors.

#### Body {#body-ref-3}

**Missing required parameters:**
```
{
  "score": null,
  "message": "Error message"
}
```

Examples of error messages:
- `"Missing 'img' file parameter"`
- `"Missing 'bed_polygon' parameter"`

**Platform not found (semantic validation error):**
```
{
  "score": null,
  "message": "Print bed is not found in the expected position."
}
```

This error occurs when the `bed_polygon` coordinates do not match the actual print bed position in the image. This may indicate:
- Incorrect `bed_polygon` coordinates
- The print bed is not visible in the image
- The image does not contain the expected print bed area

## DELETE `/ent/partners/api/elegoo/bed_readiness_ref/` {#delete-entpartnersapielegoobed-readiness-ref}

Resets the stored reference image for the device. After this call, subsequent calls to [`/ent/partners/api/elegoo/bed_readiness/`](#post-entpartnersapielegoobed-readiness) will operate without a reference until a new one is established via [`POST /ent/partners/api/elegoo/bed_readiness_ref/`](#post-entpartnersapielegoobed-readiness-ref).

### Request {#request-delete-ref}

This DELETE request should be sent as `multipart/form-data` format.

#### Form parameters {#form-parameters-delete-ref}

- `serial_no`: The device serial number. Required for authentication.
- `access_token`: The access token for the device. Required for authentication.

### Response {#response-delete-ref}

#### Status code: `200` {#status-code-delete-ref-200}

Reference image was reset successfully. The response body is empty.

#### Status code: `401` {#status-code-delete-ref-401}

Authentication failed. This can occur when:
- Missing `serial_no` or `access_token`
- Invalid credentials or expired access token

#### Body {#body-delete-ref-1}

```
{
  "error": "serial_no and access_token are required"
}
```

or

```
{
  "error": "Invalid credentials"
}
```

**Note:** Expired access tokens will also return the "Invalid credentials" error message.

## POST `/ent/partners/api/elegoo/bed_readiness_baseline/` {#post-entpartnersapielegoobed-readiness-baseline}

Uploads one or more photos of the device's **empty** print bed. The server keeps the most recent photos for the device (currently the last 5, first in, first out) and builds the device's baseline from them in the background. Once the baseline is ready, subsequent calls to [`/ent/partners/api/elegoo/bed_readiness/`](#post-entpartnersapielegoobed-readiness) from this device are scored by a model set up for this device. Until then, and if a baseline cannot be built, detection continues to work as before.

Take the baseline photos under the same conditions as the detection photos: the same camera position, the same bed height, the print head parked in the same place, and the same lighting. Photos taken at different times of day, or under different lighting, make a better baseline than photos taken within the same second, and can be added in later calls.

### Request {#request-baseline}

This POST request should be sent as `multipart/form-data` format.

#### Form parameters {#form-parameters-baseline}

- `serial_no`: The device serial number. Required for authentication.
- `access_token`: The access token for the device. Required for authentication.
- `bed_polygon`: JSON array of exactly 5 [x, y] coordinate pairs defining the bed region of interest, in the photo's pixel coordinates. Required. The server uses it to locate the print bed in the photos.
- `img`: One or more photos of the empty print bed, in JPEG format, in the order they were taken. Required. Send several photos as repeated `img` parts in one request, or one photo per request; both are equivalent. We recommend 5 photos at first setup. All photos kept for a device must have the same width and height.

### Response {#response-baseline}

#### Status code: `200` {#status-code-baseline-200}

The photos were received and stored. The response body is empty. Processing happens in the background; nothing waits on it, and no further call is needed.

#### Status code: `400` {#status-code-baseline-400}

API request was NOT processed successfully due to validation errors. No photo was stored.

#### Body {#body-baseline-1}

```
{
  "error": "Detailed error message"
}
```

Examples of error messages:
- `"Invalid JSON in bed_polygon parameter: {error details}"`
- `"Invalid parameter: bed_polygon must be a list of exactly 5 points"`
- `"Image could not be decoded as JPEG"`
- `"Image size differs from the photos already stored for this device"`

#### Status code: `401` {#status-code-baseline-401}

Authentication failed. This can occur when:
- Missing `serial_no` or `access_token`
- Invalid credentials or expired access token

#### Body {#body-baseline-2}

```
{
  "error": "serial_no and access_token are required"
}
```

or

```
{
  "error": "Invalid credentials"
}
```

#### Status code: `422` {#status-code-baseline-422}

API request was NOT processed successfully due to missing required parameters.

#### Body {#body-baseline-3}

```
{
  "error": "Error message"
}
```

Examples of error messages:
- `"Missing 'img' file parameter"`
- `"Missing 'bed_polygon' parameter"`

## DELETE `/ent/partners/api/elegoo/bed_readiness_baseline/` {#delete-entpartnersapielegoobed-readiness-baseline}

Deletes the stored baseline photos and the baseline for the device. After this call, subsequent calls to [`/ent/partners/api/elegoo/bed_readiness/`](#post-entpartnersapielegoobed-readiness) are processed as they were before the device had a baseline, until new photos are uploaded via [`POST /ent/partners/api/elegoo/bed_readiness_baseline/`](#post-entpartnersapielegoobed-readiness-baseline).

Call this before uploading new photos whenever the old ones no longer match the camera view, for example after a factory reset or after the camera has been serviced or replaced. To refresh the baseline without such a change, simply upload new photos; the old baseline stays in use until the new one is ready.

### Request {#request-delete-baseline}

This DELETE request should be sent as `multipart/form-data` format.

#### Form parameters {#form-parameters-delete-baseline}

- `serial_no`: The device serial number. Required for authentication.
- `access_token`: The access token for the device. Required for authentication.

### Response {#response-delete-baseline}

#### Status code: `200` {#status-code-delete-baseline-200}

The baseline photos and baseline were deleted. The response body is empty.

#### Status code: `401` {#status-code-delete-baseline-401}

Authentication failed. This can occur when:
- Missing `serial_no` or `access_token`
- Invalid credentials or expired access token

#### Body {#body-delete-baseline-1}

```
{
  "error": "serial_no and access_token are required"
}
```

or

```
{
  "error": "Invalid credentials"
}
```

## Usage Example {#usage-example}

```bash
curl -X POST https://elegoo-app.obico.io/ent/partners/api/elegoo/bed_readiness/ \
  -F "serial_no=ELEGOO_DEVICE_001" \
  -F "access_token=your_access_token_here" \
  -F "img=@/path/to/bed_snapshot.jpg" \
  -F "bed_polygon=[[100,100],[400,100],[400,300],[100,300]]" \
  -F "sensitivity=5"
```

Uploading five baseline photos of the empty bed in one request:

```bash
curl -X POST https://elegoo-app.obico.io/ent/partners/api/elegoo/bed_readiness_baseline/ \
  -F "serial_no=ELEGOO_DEVICE_001" \
  -F "access_token=your_access_token_here" \
  -F "bed_polygon=[[100,100],[400,100],[400,300],[100,300]]" \
  -F "img=@/path/to/empty_bed_1.jpg" \
  -F "img=@/path/to/empty_bed_2.jpg" \
  -F "img=@/path/to/empty_bed_3.jpg" \
  -F "img=@/path/to/empty_bed_4.jpg" \
  -F "img=@/path/to/empty_bed_5.jpg"
```

### Bed Polygon Format
The `bed_polygon` parameter should be a JSON array of coordinate pairs defining the print bed area. For example:
- **Rectangular bed**: `[[x1,y1],[x2,y2],[x3,y3],[x4,y4]]`
- **Circular bed**: `[[center_x,center_y-radius],[center_x+radius,center_y],[center_x,center_y+radius],[center_x-radius,center_y]]`

:::warning
Passing the wrong `bed_polygon` will result in unpredictable result.
:::

:::tip
Make sure to register your device credentials using the [Elegoo-Obico Access Token API](./elegoo-obico-access-token.md) before calling the bed readiness detection API.
:::