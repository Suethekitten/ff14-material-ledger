// MIT License
//
// Copyright (c) 2026 Suethekitten
// Derived from Rimefox Windows OCR Host (rimefox-ocr-host, MIT License).
//
// Permission is hereby granted, free of charge, to any person obtaining a copy
// of this software and associated documentation files (the "Software"), to deal
// in the Software without restriction, including without limitation the rights
// to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
// copies of the Software, and to permit persons to whom the Software is
// furnished to do so, subject to the following conditions:
//
// The above copyright notice and this permission notice shall be included in all
// copies or substantial portions of the Software.
//
// THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
// IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
// FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
// AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
// LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
// OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
// SOFTWARE.

using System.Runtime.InteropServices;
using System.Text;
using System.Text.Json;
using System.Text.Json.Serialization;
using Windows.Globalization;
using Windows.Graphics.Imaging;
using Windows.Media.Ocr;
using Windows.Storage.Streams;

internal static class Program
{
    const string HelperVersion = "0.13.0";
    const int MaxInputSide = 8192;
    const int MaxScaledDimensionCap = 4096;
    const int MaxImageBytes = 32 * 1024 * 1024;

    static readonly UTF8Encoding Utf8NoBom = new(false);
    static string? CachedKey;
    static byte[]? CachedBgra;
    static int CachedWidth, CachedHeight;

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode)]
    static extern int GetCurrentPackageFullName(ref uint length, StringBuilder? name);

    static int Main(string[] args)
    {
        Console.InputEncoding = Utf8NoBom;
        Console.OutputEncoding = Utf8NoBom;
        if (args.Contains("--version")) { Console.WriteLine($"ff14-ocr-helper {HelperVersion}"); return 0; }
        if (args.Contains("--diagnose")) { WriteJsonLine(Console.Out, BuildDiagnose("diag")); return 0; }
        return RunStdioLoop();
    }

    static int RunStdioLoop()
    {
        using var reader = new StreamReader(Console.OpenStandardInput(), Utf8NoBom, false, 65536);
        using var writer = new StreamWriter(Console.OpenStandardOutput(), Utf8NoBom, 65536) { AutoFlush = true };

        while (true)
        {
            string? line;
            try { line = reader.ReadLine(); } catch (IOException) { return 0; }
            if (line == null) return 0;
            if (string.IsNullOrWhiteSpace(line)) continue;

            RpcRequest? req;
            try { req = JsonSerializer.Deserialize(line, HelperJsonContext.Default.RpcRequest); }
            catch (JsonException) { WriteJsonLine(writer, MakeError("r0", "bad_request", "invalid JSON line")); continue; }
            if (req == null) { WriteJsonLine(writer, MakeError("r0", "bad_request", "empty request")); continue; }

            string id = string.IsNullOrWhiteSpace(req.Id) ? "r0" : req.Id;
            string reqType = (req.Type ?? "recognize").Trim().ToLowerInvariant();
            if (reqType is "quit" or "exit") { WriteJsonLine(writer, new SimpleResponse(id, "bye", true)); return 0; }
            if (reqType == "diagnose") { WriteJsonLine(writer, BuildDiagnose(id)); continue; }

            try
            {
                switch (reqType)
                {
                    case "recognize": WriteJsonLine(writer, RecognizeAsync(req, id).GetAwaiter().GetResult()); break;
                    case "probe": WriteJsonLine(writer, ProbeAsync(req, id).GetAwaiter().GetResult()); break;
                    case "to_png": WriteJsonLine(writer, ToPngAsync(req, id).GetAwaiter().GetResult()); break;
                    default: WriteJsonLine(writer, MakeError(id, "bad_request", $"unknown request type: {req.Type}")); break;
                }
            }
            catch (OcrFailure e) { WriteJsonLine(writer, MakeError(id, e.Code, e.Message)); }
            catch (Exception e) { WriteJsonLine(writer, MakeError(id, "internal", $"{e.GetType().Name}: {e.Message}")); }
        }
    }

    static void WriteJsonLine<T>(TextWriter writer, T value)
    {
        string json = value switch
        {
            DiagnoseResponse d => JsonSerializer.Serialize(d, HelperJsonContext.Default.DiagnoseResponse),
            RecognizeResponse r => JsonSerializer.Serialize(r, HelperJsonContext.Default.RecognizeResponse),
            ProbeResponse p => JsonSerializer.Serialize(p, HelperJsonContext.Default.ProbeResponse),
            ToPngResponse t => JsonSerializer.Serialize(t, HelperJsonContext.Default.ToPngResponse),
            SimpleResponse s => JsonSerializer.Serialize(s, HelperJsonContext.Default.SimpleResponse),
            ErrorResponse e => JsonSerializer.Serialize(e, HelperJsonContext.Default.ErrorResponse),
            _ => throw new InvalidOperationException("Unsupported response type")
        };
        writer.WriteLine(json);
        writer.Flush();
    }

    static ErrorResponse MakeError(string id, string code, string msg) => new(id, false, new ErrorDetail(code, msg));

    static string[] GetInstalledLanguages() =>
        OcrEngine.AvailableRecognizerLanguages.Select(l => l.LanguageTag).Take(64).ToArray();

    static string CanonicalLanguage(string tag) => tag.Trim().ToLowerInvariant() switch
    {
        "zh-cn" or "zh-sg" or "zh-chs" => "zh-hans",
        "zh-tw" or "zh-hk" or "zh-mo" or "zh-cht" => "zh-hant",
        var lower => lower
    };

    static string? MatchLanguage(string tag, string[] installed)
    {
        var wanted = CanonicalLanguage(tag);
        return installed.FirstOrDefault(l => CanonicalLanguage(l) == wanted)
            ?? installed.FirstOrDefault(l => CanonicalLanguage(l).StartsWith(wanted + "-", StringComparison.Ordinal));
    }

    static DiagnoseResponse BuildDiagnose(string id)
    {
        uint length = 0;
        bool packaged = GetCurrentPackageFullName(ref length, null) != 15700;
        string[] languages = [];
        string apiStatus = "unsupported", message = "";
        bool zhHansReady = false;
        try
        {
            _ = OcrEngine.MaxImageDimension;
            languages = GetInstalledLanguages();
            zhHansReady = MatchLanguage("zh-Hans", languages) != null;
            apiStatus = zhHansReady ? "ready" : "language_unavailable";
        }
        catch (Exception e) { apiStatus = "error"; message = $"{e.GetType().Name}: {e.Message}"; }
        return new DiagnoseResponse(id, apiStatus == "ready" && zhHansReady, HelperVersion, packaged, apiStatus, zhHansReady, languages, message);
    }

    static Language SelectLanguage(string? requestedTag)
    {
        string wanted = string.IsNullOrWhiteSpace(requestedTag) ? "zh-Hans" : requestedTag!;
        var installed = GetInstalledLanguages();
        var selected = MatchLanguage(wanted, installed)
            ?? throw new OcrFailure("language_unavailable",
                $"Requested OCR language '{wanted}' is not installed. Available: [{string.Join(", ", installed)}]");
        return new Language(selected);
    }

    static (string FullPath, string CacheKey, byte[]? RawBytes) ResolveInputFile(string? rawPath)
    {
        if (string.IsNullOrWhiteSpace(rawPath)) throw new OcrFailure("bad_request", "missing 'path'");
        string fullPath;
        try { fullPath = Path.GetFullPath(rawPath!); } catch (Exception) { throw new OcrFailure("bad_request", "invalid file path"); }
        var info = new FileInfo(fullPath);
        if (!info.Exists) throw new OcrFailure("file_not_found", $"image file not found: {fullPath}");
        if (info.Length <= 0 || info.Length > MaxImageBytes) throw new OcrFailure("too_large", $"image file size ({info.Length}) out of range");
        string key = $"{fullPath}|{info.Length}|{info.LastWriteTimeUtc.Ticks}";
        return (fullPath, key, CachedKey == key ? null : File.ReadAllBytes(fullPath));
    }

    static async Task<BitmapDecoder> CreateDecoderAsync(byte[] bytes)
    {
        var stream = new InMemoryRandomAccessStream();
        try
        {
            using (var writer = new DataWriter(stream))
            {
                writer.WriteBytes(bytes);
                await writer.StoreAsync();
                writer.DetachStream();
            }
            stream.Seek(0);
            return await BitmapDecoder.CreateAsync(stream);
        }
        catch (Exception e) { stream.Dispose(); throw new OcrFailure("bad_request", $"image cannot be decoded: {e.Message}"); }
    }

    static (int W, int H) ValidateDimensions(BitmapDecoder decoder)
    {
        int w = (int)decoder.PixelWidth, h = (int)decoder.PixelHeight;
        if (w < 1 || h < 1 || w > MaxInputSide || h > MaxInputSide)
            throw new OcrFailure("bad_request", $"image dimensions {w}x{h} out of supported range");
        return (w, h);
    }

    static async Task<(byte[] Bgra, int Width, int Height)> EnsureOriginalBgraAsync(
        string cacheKey, byte[]? rawBytes, BitmapDecoder? decoder)
    {
        if (CachedKey == cacheKey && CachedBgra != null && CachedWidth > 0 && CachedHeight > 0)
            return (CachedBgra, CachedWidth, CachedHeight);

        decoder ??= await CreateDecoderAsync(rawBytes!);
        var (origW, origH) = ValidateDimensions(decoder);
        using var rawBitmap = await decoder.GetSoftwareBitmapAsync(
            BitmapPixelFormat.Bgra8, BitmapAlphaMode.Straight, new BitmapTransform(),
            ExifOrientationMode.IgnoreExifOrientation, ColorManagementMode.DoNotColorManage);

        uint byteLen = (uint)(origW * origH * 4);
        var winrtBuf = new Windows.Storage.Streams.Buffer(byteLen);
        rawBitmap.CopyToBuffer(winrtBuf);
        var bgra = new byte[byteLen];
        using (var dataReader = DataReader.FromBuffer(winrtBuf)) dataReader.ReadBytes(bgra);

        CachedKey = cacheKey; CachedBgra = bgra; CachedWidth = origW; CachedHeight = origH;
        return (bgra, origW, origH);
    }

    static async Task<RecognizeResponse> RecognizeAsync(RpcRequest req, string id)
    {
        double requestedScale = req.Scale ?? 2.0;
        if (double.IsNaN(requestedScale) || double.IsInfinity(requestedScale) || requestedScale < 0.25 || requestedScale > 6.0)
            throw new OcrFailure("bad_request", "scale must be between 0.25 and 6.0");

        var language = SelectLanguage(req.Lang);
        var engine = OcrEngine.TryCreateFromLanguage(language)
            ?? throw new OcrFailure("language_unavailable", $"failed to create OcrEngine for {language.LanguageTag}");

        var (fullPath, cacheKey, rawBytes) = ResolveInputFile(req.Path);
        rawBytes ??= File.ReadAllBytes(fullPath);
        var decoder = await CreateDecoderAsync(rawBytes);
        var (origW, origH) = ValidateDimensions(decoder);

        int maxDim = Math.Min((int)OcrEngine.MaxImageDimension, MaxScaledDimensionCap);
        double effectiveScale = Math.Min(requestedScale, (double)maxDim / Math.Max(origW, origH));
        uint scaledW = (uint)Math.Max(1, Math.Round(origW * effectiveScale));
        uint scaledH = (uint)Math.Max(1, Math.Round(origH * effectiveScale));

        var transform = new BitmapTransform();
        if (scaledW != (uint)origW || scaledH != (uint)origH)
        {
            transform.ScaledWidth = scaledW;
            transform.ScaledHeight = scaledH;
            transform.InterpolationMode = effectiveScale > 1.0 ? BitmapInterpolationMode.Cubic : BitmapInterpolationMode.Fant;
        }

        using var bitmap = await decoder.GetSoftwareBitmapAsync(
            BitmapPixelFormat.Bgra8, BitmapAlphaMode.Premultiplied, transform,
            ExifOrientationMode.IgnoreExifOrientation, ColorManagementMode.DoNotColorManage);

        await EnsureOriginalBgraAsync(cacheKey, rawBytes, decoder);
        var result = await engine.RecognizeAsync(bitmap);
        var lines = ExtractLines(result, origW, origH, bitmap.PixelWidth, bitmap.PixelHeight);
        return new RecognizeResponse(id, true, origW, origH, Math.Round((double)bitmap.PixelWidth / origW, 4), lines);
    }

    static List<OcrLineDto> ExtractLines(OcrResult result, int origW, int origH, int scaledW, int scaledH)
    {
        double angle = result.TextAngle ?? 0;
        double rad = angle * Math.PI / 180.0, cos = Math.Cos(rad), sin = Math.Sin(rad);
        double cx = scaledW / 2.0, cy = scaledH / 2.0;
        double sx = (double)origW / scaledW, sy = (double)origH / scaledH;

        (double X, double Y) ToSource(double x, double y) => angle == 0
            ? (x, y)
            : (cx + (x - cx) * cos - (y - cy) * sin, cy + (x - cx) * sin + (y - cy) * cos);

        double[] MapRect(Windows.Foundation.Rect rect)
        {
            var pts = new[] { ToSource(rect.Left, rect.Top), ToSource(rect.Right, rect.Top), ToSource(rect.Right, rect.Bottom), ToSource(rect.Left, rect.Bottom) };
            double left = Math.Max(0, pts.Min(p => p.X)) * sx, top = Math.Max(0, pts.Min(p => p.Y)) * sy;
            double right = Math.Min(scaledW, pts.Max(p => p.X)) * sx, bottom = Math.Min(scaledH, pts.Max(p => p.Y)) * sy;
            return [Math.Round(left, 2), Math.Round(top, 2), Math.Round(Math.Max(0, right - left), 2), Math.Round(Math.Max(0, bottom - top), 2)];
        }

        var lines = new List<OcrLineDto>();
        foreach (var line in result.Lines)
        {
            string cleaned = CleanCjk(line.Text);
            if (string.IsNullOrWhiteSpace(cleaned) || line.Words.Count == 0) continue;
            var words = new List<OcrWordDto>(line.Words.Count);
            double minLeft = double.MaxValue, minTop = double.MaxValue, maxRight = 0, maxBottom = 0;
            foreach (var w in line.Words)
            {
                var wbox = MapRect(w.BoundingRect);
                words.Add(new OcrWordDto(w.Text, wbox));
                if (wbox[0] < minLeft) minLeft = wbox[0];
                if (wbox[1] < minTop) minTop = wbox[1];
                if (wbox[0] + wbox[2] > maxRight) maxRight = wbox[0] + wbox[2];
                if (wbox[1] + wbox[3] > maxBottom) maxBottom = wbox[1] + wbox[3];
            }
            lines.Add(new OcrLineDto(cleaned, [Math.Round(minLeft, 2), Math.Round(minTop, 2), Math.Round(Math.Max(0, maxRight - minLeft), 2), Math.Round(Math.Max(0, maxBottom - minTop), 2)], words));
        }
        return lines;
    }

    static async Task<ProbeResponse> ProbeAsync(RpcRequest req, string id)
    {
        var boxes = req.Boxes;
        if (boxes is not { Count: > 0 } || boxes.Count > 256)
            throw new OcrFailure("bad_request", "boxes must contain 1..256 items");

        var (_, cacheKey, rawBytes) = ResolveInputFile(req.Path);
        var (bgra, imgW, imgH) = await EnsureOriginalBgraAsync(cacheKey, rawBytes, null);
        var probes = new List<ProbeBoxResult>(boxes.Count);

        foreach (var spec in boxes)
        {
            if (spec.Box == null || spec.Box.Length < 4) continue;
            int x0 = Math.Clamp((int)Math.Floor(spec.Box[0]), 0, imgW - 1);
            int y0 = Math.Clamp((int)Math.Floor(spec.Box[1]), 0, imgH - 1);
            int x1 = Math.Clamp((int)Math.Ceiling(spec.Box[0] + spec.Box[2]), x0 + 1, imgW);
            int y1 = Math.Clamp((int)Math.Ceiling(spec.Box[1] + spec.Box[3]), y0 + 1, imgH);

            int whiteCount = 0, greenCount = 0, redCount = 0, darkCount = 0, maxRedOverBlue = 0, maxGreenOverRed = 0;
            for (int y = y0; y < y1; y++)
            {
                int rowOffset = y * imgW * 4;
                for (int x = x0; x < x1; x++)
                {
                    int idx = rowOffset + x * 4;
                    int b = bgra[idx], g = bgra[idx + 1], r = bgra[idx + 2];
                    if (r - b > maxRedOverBlue) maxRedOverBlue = r - b;
                    if (g - r > maxGreenOverRed) maxGreenOverRed = g - r;
                    int maxC = Math.Max(r, Math.Max(g, b)), minC = Math.Min(r, Math.Min(g, b));
                    if (maxC <= 26) darkCount++;
                    if (r >= 155 && (r - b) >= 70 && (r - g) >= 20) redCount++;
                    if (minC >= 170 && (maxC - minC) <= 45) whiteCount++;
                    if (g >= 145 && (g - r) >= 40 && (g - b) >= 45) greenCount++;
                }
            }
            probes.Add(new ProbeBoxResult(spec.Id ?? "", [x0, y0, x1 - x0, y1 - y0], whiteCount, greenCount, redCount, darkCount, maxRedOverBlue, maxGreenOverRed));
        }
        return new ProbeResponse(id, true, imgW, imgH, probes);
    }

    static async Task<ToPngResponse> ToPngAsync(RpcRequest req, string id)
    {
        if (string.IsNullOrWhiteSpace(req.OutPath)) throw new OcrFailure("bad_request", "missing 'outPath'");
        string fullOut;
        try { fullOut = Path.GetFullPath(req.OutPath!); } catch (Exception) { throw new OcrFailure("bad_request", "invalid 'outPath'"); }

        var (fullIn, _, rawBytes) = ResolveInputFile(req.Path);
        rawBytes ??= File.ReadAllBytes(fullIn);
        var decoder = await CreateDecoderAsync(rawBytes);
        var (origW, origH) = ValidateDimensions(decoder);

        using var rawBitmap = await decoder.GetSoftwareBitmapAsync(
            BitmapPixelFormat.Bgra8, BitmapAlphaMode.Straight, new BitmapTransform(),
            ExifOrientationMode.IgnoreExifOrientation, ColorManagementMode.DoNotColorManage);

        using var outStream = new InMemoryRandomAccessStream();
        var encoder = await BitmapEncoder.CreateAsync(BitmapEncoder.PngEncoderId, outStream);
        encoder.SetSoftwareBitmap(rawBitmap);
        await encoder.FlushAsync();

        uint pngLen = (uint)outStream.Size;
        var pngBytes = new byte[pngLen];
        using (var reader = new DataReader(outStream.GetInputStreamAt(0)))
        {
            await reader.LoadAsync(pngLen);
            reader.ReadBytes(pngBytes);
        }
        string? parent = Path.GetDirectoryName(fullOut);
        if (!string.IsNullOrEmpty(parent)) Directory.CreateDirectory(parent);
        File.WriteAllBytes(fullOut, pngBytes);
        return new ToPngResponse(id, true, origW, origH, fullOut);
    }

    static bool IsCjk(Rune rune) =>
        rune.Value is >= 0x3400 and <= 0x9fff or >= 0xf900 and <= 0xfaff or >= 0x20000 and <= 0x323af;

    static string CleanCjk(string text)
    {
        var runes = text.EnumerateRunes().ToArray();
        var sb = new StringBuilder(text.Length);
        for (int i = 0; i < runes.Length; i++)
        {
            if (Rune.IsWhiteSpace(runes[i]) && i > 0 && IsCjk(runes[i - 1]))
            {
                int end = i;
                while (end < runes.Length && Rune.IsWhiteSpace(runes[end])) end++;
                if (end < runes.Length && IsCjk(runes[end])) { i = end - 1; continue; }
            }
            sb.Append(runes[i]);
        }
        return sb.ToString();
    }

    sealed class OcrFailure(string code, string message) : Exception(message)
    {
        public string Code { get; } = code;
    }
}

internal sealed record RpcRequest(string? Id, string? Type, string? Path, string? OutPath, double? Scale, string? Lang, List<ProbeBoxSpec>? Boxes);
internal sealed record ProbeBoxSpec(string? Id, double[]? Box);
internal sealed record ProbeBoxResult(string Id, int[] Box, int WhiteNeutralCount, int GreenCheckCount, int RedWarmCount, int DarkTooltipCount, int MaxRedOverBlue, int MaxGreenOverRed);
internal sealed record DiagnoseResponse(string Id, bool Ok, string Version, bool Packaged, string ApiStatus, bool ZhHansReady, string[] Languages, string Message);
internal sealed record OcrWordDto(string Text, double[] Box);
internal sealed record OcrLineDto(string Text, double[] Box, List<OcrWordDto> Words);
internal sealed record RecognizeResponse(string Id, bool Ok, int Width, int Height, double Scale, List<OcrLineDto> Lines);
internal sealed record ProbeResponse(string Id, bool Ok, int Width, int Height, List<ProbeBoxResult> Probes);
internal sealed record ToPngResponse(string Id, bool Ok, int Width, int Height, string OutPath);
internal sealed record SimpleResponse(string Id, string Type, bool Ok);
internal sealed record ErrorDetail(string Code, string Message);
internal sealed record ErrorResponse(string Id, bool Ok, ErrorDetail Error);

[JsonSourceGenerationOptions(PropertyNamingPolicy = JsonKnownNamingPolicy.CamelCase, WriteIndented = false)]
[JsonSerializable(typeof(RpcRequest))]
[JsonSerializable(typeof(DiagnoseResponse))]
[JsonSerializable(typeof(RecognizeResponse))]
[JsonSerializable(typeof(ProbeResponse))]
[JsonSerializable(typeof(ToPngResponse))]
[JsonSerializable(typeof(SimpleResponse))]
[JsonSerializable(typeof(ErrorResponse))]
internal partial class HelperJsonContext : JsonSerializerContext;
