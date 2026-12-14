import 'package:omniscribe_client/features/workstation/process_settings.dart';

/// DTO for updating server or runtime configuration.
class ConfigUpdate {
  const ConfigUpdate({
    this.apiBase,
    this.apiKey,
    this.model,
    this.concurrency,
    this.dpi,
    this.maxImageDim,
    this.verifyModel,
    this.pipelineMode,
    this.groundedProfile,
    this.spellcheck,
    this.crossPage,
    this.preprocessPages,
    this.orientationDetection,
    this.deskew,
    this.denoise,
    this.normalizeContrast,
    this.cropCleanup,
    this.handwritingHint,
    this.confidenceThreshold,
    this.documentProcessors,
    this.ocrApiBase,
    this.ocrApiKey,
    this.ocrModel,
    this.ocrProvider,
    this.translationApiBase,
    this.translationApiKey,
    this.translationModel,
    this.translationProvider,
    this.slidingWindowWords,
    this.dualTranslate,
    this.transcriptionApiBase,
    this.transcriptionApiKey,
    this.transcriptionModel,
    this.transcriptionEngine,
    this.transcriptionLanguage,
    this.transcriptionPrompt,
    this.transcriptionTemperature,
  });

  final String? apiBase;
  final String? apiKey;
  final String? model;
  final int? concurrency;
  final int? dpi;
  final int? maxImageDim;
  final bool? verifyModel;
  final PipelineMode? pipelineMode;
  final String? groundedProfile;
  final SpellcheckMode? spellcheck;
  final bool? crossPage;
  final bool? preprocessPages;
  final bool? orientationDetection;
  final bool? deskew;
  final bool? denoise;
  final bool? normalizeContrast;
  final bool? cropCleanup;
  final bool? handwritingHint;
  final double? confidenceThreshold;
  final List<DocumentProcessorName>? documentProcessors;
  final String? ocrApiBase;
  final String? ocrApiKey;
  final String? ocrModel;
  final String? ocrProvider;
  final String? translationApiBase;
  final String? translationApiKey;
  final String? translationModel;
  final String? translationProvider;
  final int? slidingWindowWords;
  final bool? dualTranslate;
  final String? transcriptionApiBase;
  final String? transcriptionApiKey;
  final String? transcriptionModel;
  final String? transcriptionEngine;
  final String? transcriptionLanguage;
  final String? transcriptionPrompt;
  final double? transcriptionTemperature;

  factory ConfigUpdate.fromJson(Map<String, dynamic> json) {
    List<DocumentProcessorName>? procs;
    if (json['document_processors'] is List) {
      procs = (json['document_processors'] as List)
          .map((e) => DocumentProcessorName.tryFromString(e.toString()))
          .whereType<DocumentProcessorName>()
          .toList();
    }

    return ConfigUpdate(
      apiBase: json['api_base']?.toString(),
      apiKey: json['api_key']?.toString(),
      model: json['model']?.toString(),
      concurrency: (json['concurrency'] as num?)?.toInt(),
      dpi: (json['dpi'] as num?)?.toInt(),
      maxImageDim: (json['max_image_dim'] as num?)?.toInt(),
      verifyModel: json['verify_model'] as bool?,
      pipelineMode: json['pipeline_mode'] != null
          ? PipelineMode.fromString(json['pipeline_mode'].toString())
          : null,
      groundedProfile: json['grounded_profile']?.toString(),
      spellcheck: json['spellcheck'] != null
          ? SpellcheckMode.fromString(json['spellcheck'].toString())
          : null,
      crossPage: json['cross_page'] as bool?,
      preprocessPages: json['preprocess_pages'] as bool?,
      orientationDetection: json['orientation_detection'] as bool?,
      deskew: json['deskew'] as bool?,
      denoise: json['denoise'] as bool?,
      normalizeContrast: json['normalize_contrast'] as bool?,
      cropCleanup: json['crop_cleanup'] as bool?,
      handwritingHint: json['handwriting_hint'] as bool?,
      confidenceThreshold: (json['confidence_threshold'] as num?)?.toDouble(),
      documentProcessors: procs,
      ocrApiBase: json['ocr_api_base']?.toString(),
      ocrApiKey: json['ocr_api_key']?.toString(),
      ocrModel: json['ocr_model']?.toString(),
      ocrProvider: json['ocr_provider']?.toString(),
      translationApiBase: json['translation_api_base']?.toString(),
      translationApiKey: json['translation_api_key']?.toString(),
      translationModel: json['translation_model']?.toString(),
      translationProvider: json['translation_provider']?.toString(),
      slidingWindowWords: (json['sliding_window_words'] as num?)?.toInt(),
      dualTranslate: json['dual_translate'] as bool?,
      transcriptionApiBase: json['transcription_api_base']?.toString(),
      transcriptionApiKey: json['transcription_api_key']?.toString(),
      transcriptionModel: json['transcription_model']?.toString(),
      transcriptionEngine: json['transcription_engine']?.toString(),
      transcriptionLanguage: json['transcription_language']?.toString(),
      transcriptionPrompt: json['transcription_prompt']?.toString(),
      transcriptionTemperature:
          (json['transcription_temperature'] as num?)?.toDouble(),
    );
  }

  Map<String, dynamic> toJson() {
    final map = <String, dynamic>{};
    void addIfNonNull(String key, dynamic value) {
      if (value != null) map[key] = value;
    }

    addIfNonNull('api_base', apiBase);
    addIfNonNull('api_key', apiKey);
    addIfNonNull('model', model);
    addIfNonNull('concurrency', concurrency);
    addIfNonNull('dpi', dpi);
    addIfNonNull('max_image_dim', maxImageDim);
    addIfNonNull('verify_model', verifyModel);
    addIfNonNull('pipeline_mode', pipelineMode?.value);
    addIfNonNull('grounded_profile', groundedProfile);
    addIfNonNull('spellcheck', spellcheck?.value);
    addIfNonNull('cross_page', crossPage);
    addIfNonNull('preprocess_pages', preprocessPages);
    addIfNonNull('orientation_detection', orientationDetection);
    addIfNonNull('deskew', deskew);
    addIfNonNull('denoise', denoise);
    addIfNonNull('normalize_contrast', normalizeContrast);
    addIfNonNull('crop_cleanup', cropCleanup);
    addIfNonNull('handwriting_hint', handwritingHint);
    addIfNonNull('confidence_threshold', confidenceThreshold);
    if (documentProcessors != null) {
      map['document_processors'] =
          documentProcessors!.map((p) => p.value).toList();
    }
    addIfNonNull('ocr_api_base', ocrApiBase);
    addIfNonNull('ocr_api_key', ocrApiKey);
    addIfNonNull('ocr_model', ocrModel);
    addIfNonNull('ocr_provider', ocrProvider);
    addIfNonNull('translation_api_base', translationApiBase);
    addIfNonNull('translation_api_key', translationApiKey);
    addIfNonNull('translation_model', translationModel);
    addIfNonNull('translation_provider', translationProvider);
    addIfNonNull('sliding_window_words', slidingWindowWords);
    addIfNonNull('dual_translate', dualTranslate);
    addIfNonNull('transcription_api_base', transcriptionApiBase);
    addIfNonNull('transcription_api_key', transcriptionApiKey);
    addIfNonNull('transcription_model', transcriptionModel);
    addIfNonNull('transcription_engine', transcriptionEngine);
    addIfNonNull('transcription_language', transcriptionLanguage);
    addIfNonNull('transcription_prompt', transcriptionPrompt);
    addIfNonNull('transcription_temperature', transcriptionTemperature);
    return map;
  }
}

/// Response payload from GET /api/config
class RuntimeConfig {
  const RuntimeConfig({
    required this.apiBase,
    required this.apiKey,
    required this.model,
    required this.concurrency,
    required this.dpi,
    required this.maxImageDim,
    required this.verifyModel,
    required this.pipelineMode,
    this.groundedProfile,
    required this.spellcheck,
    required this.crossPage,
    required this.preprocessPages,
    required this.orientationDetection,
    required this.deskew,
    required this.denoise,
    required this.normalizeContrast,
    required this.cropCleanup,
    required this.documentProcessors,
    this.useAsync,
    this.ocrModel,
    this.ocrApiBase,
    this.ocrApiKey,
    this.ocrProvider,
    this.translationModel,
    this.translationApiBase,
    this.translationApiKey,
    this.translationProvider,
    this.slidingWindowWords,
    this.dualTranslate,
    this.transcriptionModel,
    this.transcriptionApiBase,
    this.transcriptionApiKey,
    this.transcriptionEngine,
    this.transcriptionLanguage,
    this.transcriptionPrompt,
    this.transcriptionTemperature,
    this.maxUploadBytes,
    this.maxUploadMb,
  });

  final String apiBase;
  final String apiKey;
  final String model;
  final int concurrency;
  final int dpi;
  final int maxImageDim;
  final bool verifyModel;
  final String pipelineMode;
  final String? groundedProfile;
  final String spellcheck;
  final bool crossPage;
  final bool preprocessPages;
  final bool orientationDetection;
  final bool deskew;
  final bool denoise;
  final bool normalizeContrast;
  final bool cropCleanup;
  final List<String> documentProcessors;
  final bool? useAsync;
  final String? ocrModel;
  final String? ocrApiBase;
  final String? ocrApiKey;
  final String? ocrProvider;
  final String? translationModel;
  final String? translationApiBase;
  final String? translationApiKey;
  final String? translationProvider;
  final int? slidingWindowWords;
  final bool? dualTranslate;
  final String? transcriptionModel;
  final String? transcriptionApiBase;
  final String? transcriptionApiKey;
  final String? transcriptionEngine;
  final String? transcriptionLanguage;
  final String? transcriptionPrompt;
  final double? transcriptionTemperature;
  final int? maxUploadBytes;
  final int? maxUploadMb;

  factory RuntimeConfig.fromJson(Map<String, dynamic> json) {
    final procs = <String>[];
    if (json['document_processors'] is List) {
      for (final item in json['document_processors'] as List) {
        procs.add(item.toString());
      }
    }

    int? uploadBytes = (json['max_upload_bytes'] as num?)?.toInt();
    int? uploadMb;
    if (json['security'] is Map<String, dynamic>) {
      final sec = json['security'] as Map<String, dynamic>;
      uploadBytes ??= (sec['max_upload_bytes'] as num?)?.toInt();
      uploadMb = (sec['max_upload_mb'] as num?)?.toInt();
    }

    return RuntimeConfig(
      apiBase: json['api_base']?.toString() ?? '',
      apiKey: json['api_key']?.toString() ?? '',
      model: json['model']?.toString() ?? '',
      concurrency: (json['concurrency'] as num?)?.toInt() ?? 3,
      dpi: (json['dpi'] as num?)?.toInt() ?? 192,
      maxImageDim: (json['max_image_dim'] as num?)?.toInt() ?? 1024,
      verifyModel: json['verify_model'] as bool? ?? true,
      pipelineMode: json['pipeline_mode']?.toString() ?? 'grounded',
      groundedProfile: json['grounded_profile']?.toString(),
      spellcheck: json['spellcheck']?.toString() ?? 'none',
      crossPage: json['cross_page'] as bool? ?? false,
      preprocessPages: json['preprocess_pages'] as bool? ?? false,
      orientationDetection: json['orientation_detection'] as bool? ?? false,
      deskew: json['deskew'] as bool? ?? false,
      denoise: json['denoise'] as bool? ?? false,
      normalizeContrast: json['normalize_contrast'] as bool? ?? false,
      cropCleanup: json['crop_cleanup'] as bool? ?? false,
      documentProcessors: procs,
      useAsync: json['use_async'] as bool?,
      ocrModel: json['ocr_model']?.toString(),
      ocrApiBase: json['ocr_api_base']?.toString(),
      ocrApiKey: json['ocr_api_key']?.toString(),
      ocrProvider: json['ocr_provider']?.toString(),
      translationModel: json['translation_model']?.toString(),
      translationApiBase: json['translation_api_base']?.toString(),
      translationApiKey: json['translation_api_key']?.toString(),
      translationProvider: json['translation_provider']?.toString(),
      slidingWindowWords: (json['sliding_window_words'] as num?)?.toInt(),
      dualTranslate: json['dual_translate'] as bool?,
      transcriptionModel: json['transcription_model']?.toString(),
      transcriptionApiBase: json['transcription_api_base']?.toString(),
      transcriptionApiKey: json['transcription_api_key']?.toString(),
      transcriptionEngine: json['transcription_engine']?.toString(),
      transcriptionLanguage: json['transcription_language']?.toString(),
      transcriptionPrompt: json['transcription_prompt']?.toString(),
      transcriptionTemperature:
          (json['transcription_temperature'] as num?)?.toDouble(),
      maxUploadBytes: uploadBytes,
      maxUploadMb: uploadMb,
    );
  }

  Map<String, dynamic> toJson() {
    return <String, dynamic>{
      'api_base': apiBase,
      'api_key': apiKey,
      'model': model,
      'concurrency': concurrency,
      'dpi': dpi,
      'max_image_dim': maxImageDim,
      'verify_model': verifyModel,
      'pipeline_mode': pipelineMode,
      if (groundedProfile != null) 'grounded_profile': groundedProfile,
      'spellcheck': spellcheck,
      'cross_page': crossPage,
      'preprocess_pages': preprocessPages,
      'orientation_detection': orientationDetection,
      'deskew': deskew,
      'denoise': denoise,
      'normalize_contrast': normalizeContrast,
      'crop_cleanup': cropCleanup,
      'document_processors': documentProcessors,
      'use_async': useAsync,
      'ocr_model': ocrModel,
      'ocr_api_base': ocrApiBase,
      'ocr_api_key': ocrApiKey,
      'ocr_provider': ocrProvider,
      'translation_model': translationModel,
      'translation_api_base': translationApiBase,
      'translation_api_key': translationApiKey,
      'translation_provider': translationProvider,
      'sliding_window_words': slidingWindowWords,
      'dual_translate': dualTranslate,
      'transcription_model': transcriptionModel,
      'transcription_api_base': transcriptionApiBase,
      'transcription_api_key': transcriptionApiKey,
      'transcription_engine': transcriptionEngine,
      'transcription_language': transcriptionLanguage,
      'transcription_prompt': transcriptionPrompt,
      'transcription_temperature': transcriptionTemperature,
      'max_upload_bytes': maxUploadBytes,
      'security': maxUploadBytes != null || maxUploadMb != null
          ? {
              if (maxUploadBytes != null) 'max_upload_bytes': maxUploadBytes,
              if (maxUploadMb != null) 'max_upload_mb': maxUploadMb,
            }
          : null,
    };
  }
}
