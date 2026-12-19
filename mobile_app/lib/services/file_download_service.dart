import 'dart:typed_data';
import 'file_download_helper_io.dart'
    if (dart.library.html) 'file_download_helper_web.dart' as impl;

/// Dosyaları paylaşım ekranı açmadan doğrudan cihazın İndirilenler (Downloads) klasörüne kaydeder.
class FileDownloadService {
  static Future<String> saveToDeviceDownloads({
    required Uint8List bytes,
    required String fileName,
    required String mimeType,
  }) {
    return impl.saveFileToDeviceDownloads(
      bytes: bytes,
      fileName: fileName,
      mimeType: mimeType,
    );
  }
}
