import 'dart:io';
import 'package:flutter/services.dart';
import 'package:path_provider/path_provider.dart';

const MethodChannel _downloadsChannel = MethodChannel('com.keyvault.ai/downloads');

Future<String> saveFileToDeviceDownloads({
  required Uint8List bytes,
  required String fileName,
  required String mimeType,
}) async {
  if (Platform.isAndroid) {
    final savedPath = await _downloadsChannel.invokeMethod<String>(
      'saveToDownloads',
      <String, dynamic>{
        'fileName': fileName,
        'mimeType': mimeType,
        'bytes': bytes,
      },
    );
    if (savedPath != null && savedPath.isNotEmpty) {
      return savedPath;
    }
    throw Exception('Dosya İndirilenler klasörüne kaydedilemedi.');
  }

  // Windows / macOS / Linux / iOS için İndirilenler veya Belgeler klasörüne doğrudan kaydet
  final Directory? baseDir =
      await getDownloadsDirectory() ?? await getApplicationDocumentsDirectory();
  if (baseDir == null) {
    throw Exception('Cihaz depolama klasörüne erişilemedi.');
  }

  final Directory targetDir = Directory('${baseDir.path}/KeyVault-AI');
  if (!await targetDir.exists()) {
    await targetDir.create(recursive: true);
  }
  final File targetFile = File('${targetDir.path}/$fileName');
  await targetFile.writeAsBytes(bytes, flush: true);
  return targetFile.path;
}
