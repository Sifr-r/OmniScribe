/// Smart preset configurations for OmniScribe grounded OCR pipeline settings.
library;

import 'package:omniscribe_client/features/workstation/process_settings.dart';

/// Immutable preset model representing pre-tuned OCR processing profiles.
class SmartPreset {
  const SmartPreset({
    required this.id,
    required this.title,
    required this.description,
    required this.iconName,
    required this.badgeLabel,
    this.isPopular = false,
  });

  final String id;
  final String title;
  final String description;
  final String iconName;
  final String badgeLabel;
  final bool isPopular;

  static const standard = SmartPreset(
    id: 'standard',
    title: 'Standard Document',
    description:
        'Balanced grounded VLM OCR with reading order and structure analysis.',
    iconName: 'document',
    badgeLabel: 'Recommended',
    isPopular: true,
  );

  static const receipt = SmartPreset(
    id: 'receipt',
    title: 'Receipts & Invoices',
    description:
        'Table extraction, deskew, and contrast boost for receipts and bills.',
    iconName: 'receipt',
    badgeLabel: 'Tables & Numbers',
    isPopular: true,
  );

  static const handwriting = SmartPreset(
    id: 'handwriting',
    title: 'Handwritten Notes',
    description:
        'Contrast normalization and grounded crop repair tuned for handwritten notes.',
    iconName: 'handwriting',
    badgeLabel: 'Ink & Notes',
    isPopular: false,
  );

  static const historical = SmartPreset(
    id: 'historical',
    title: 'Archival / Faded Scan',
    description:
        'Full image restoration (deskew, denoise, contrast, crop cleanup) for faded scans.',
    iconName: 'history',
    badgeLabel: 'Auto-Cleanup',
    isPopular: false,
  );

  static const fast = SmartPreset(
    id: 'fast',
    title: 'Lightning Fast',
    description:
        'Single-pass grounded bounding-box OCR without quality repair retries.',
    iconName: 'bolt',
    badgeLabel: 'Fastest',
    isPopular: false,
  );

  static const deep = SmartPreset(
    id: 'deep',
    title: 'Deep High-Accuracy',
    description:
        'Maximum grounded accuracy with preprocessing, strict quality repair, and all processors.',
    iconName: 'target',
    badgeLabel: 'Highest Quality',
    isPopular: false,
  );

  static const List<SmartPreset> allPresets = [
    standard,
    receipt,
    handwriting,
    historical,
    fast,
    deep,
  ];

  static SmartPreset fromId(String id) {
    for (final preset in allPresets) {
      if (preset.id == id) return preset;
    }
    return standard;
  }

  static SmartPreset suggestForFilename(String? filename) {
    if (filename == null || filename.isEmpty) return standard;
    final lower = filename.toLowerCase();
    if (lower.contains('receipt') ||
        lower.contains('invoice') ||
        lower.contains('bill')) {
      return receipt;
    }
    if (lower.contains('note') ||
        lower.contains('handwritten') ||
        lower.contains('letter')) {
      return handwriting;
    }
    if (lower.contains('archive') ||
        lower.contains('old') ||
        lower.contains('scan') ||
        lower.contains('history')) {
      return historical;
    }
    return standard;
  }

  ProcessSettings apply(ProcessSettings current) => applyToSettings(current);

  ProcessSettings applyToSettings(ProcessSettings current) {
    switch (id) {
      case 'receipt':
        return current.copyWith(
          pipelineMode: PipelineMode.grounded,
          preprocessPages: true,
          orientationDetection: false,
          deskew: true,
          denoise: false,
          normalizeContrast: true,
          cropCleanup: false,
          handwritingHint: false,
          documentProcessors: const [
            DocumentProcessorName.readingOrder,
            DocumentProcessorName.qualityAnalysis,
            DocumentProcessorName.tableExtraction,
            DocumentProcessorName.layoutEnrichment,
          ],
          qualityLoopEnabled: true,
          qualityTarget: 0.88,
          qualityMaxRetries: 3,
        );
      case 'handwriting':
        return current.copyWith(
          pipelineMode: PipelineMode.grounded,
          preprocessPages: true,
          orientationDetection: false,
          deskew: false,
          denoise: false,
          normalizeContrast: true,
          cropCleanup: false,
          handwritingHint: true,
          documentProcessors: const [
            DocumentProcessorName.readingOrder,
            DocumentProcessorName.structureAnalysis,
          ],
          qualityLoopEnabled: true,
          qualityTarget: 0.85,
          qualityMaxRetries: 2,
        );
      case 'historical':
        return current.copyWith(
          pipelineMode: PipelineMode.grounded,
          preprocessPages: true,
          orientationDetection: false,
          deskew: true,
          denoise: true,
          normalizeContrast: true,
          cropCleanup: true,
          handwritingHint: false,
          documentProcessors: const [
            DocumentProcessorName.readingOrder,
            DocumentProcessorName.qualityAnalysis,
            DocumentProcessorName.layoutEnrichment,
          ],
          qualityLoopEnabled: true,
          qualityTarget: 0.90,
          qualityMaxRetries: 3,
        );
      case 'fast':
        return current.copyWith(
          pipelineMode: PipelineMode.grounded,
          preprocessPages: false,
          orientationDetection: false,
          deskew: false,
          denoise: false,
          normalizeContrast: false,
          cropCleanup: false,
          handwritingHint: false,
          documentProcessors: const [
            DocumentProcessorName.readingOrder,
          ],
          qualityLoopEnabled: false,
        );
      case 'deep':
        return current.copyWith(
          pipelineMode: PipelineMode.grounded,
          preprocessPages: true,
          orientationDetection: false,
          deskew: true,
          denoise: false,
          normalizeContrast: true,
          cropCleanup: false,
          handwritingHint: false,
          documentProcessors: const [
            DocumentProcessorName.readingOrder,
            DocumentProcessorName.qualityAnalysis,
            DocumentProcessorName.structureAnalysis,
            DocumentProcessorName.sectionAnalysis,
            DocumentProcessorName.layoutEnrichment,
            DocumentProcessorName.tableExtraction,
          ],
          qualityLoopEnabled: true,
          qualityTarget: 0.92,
          qualityMaxRetries: 3,
        );
      case 'standard':
      default:
        return current.copyWith(
          pipelineMode: PipelineMode.grounded,
          preprocessPages: false,
          orientationDetection: false,
          deskew: false,
          denoise: false,
          normalizeContrast: false,
          cropCleanup: false,
          handwritingHint: false,
          documentProcessors: const [
            DocumentProcessorName.readingOrder,
            DocumentProcessorName.structureAnalysis,
          ],
          qualityLoopEnabled: true,
          qualityTarget: 0.85,
          qualityMaxRetries: 2,
        );
    }
  }

  static SmartPreset? detectActivePreset(ProcessSettings settings) {
    for (final preset in allPresets) {
      if (_matchesPreset(preset, settings)) {
        return preset;
      }
    }
    return null;
  }

  static bool _matchesPreset(SmartPreset preset, ProcessSettings settings) {
    final expected = preset.applyToSettings(settings);

    if (settings.pipelineMode != expected.pipelineMode) return false;
    if (settings.preprocessPages != expected.preprocessPages) return false;
    if (settings.orientationDetection != expected.orientationDetection) {
      return false;
    }
    if (settings.deskew != expected.deskew) return false;
    if (settings.denoise != expected.denoise) return false;
    if (settings.normalizeContrast != expected.normalizeContrast) return false;
    if (settings.cropCleanup != expected.cropCleanup) return false;
    if ((settings.handwritingHint ?? false) !=
        (expected.handwritingHint ?? false)) {
      return false;
    }
    if (settings.qualityRepairEnabled != expected.qualityRepairEnabled) {
      return false;
    }
    if (expected.qualityRepairEnabled) {
      final actualTarget = settings.qualityTarget ?? 0.85;
      final expectedTarget = expected.qualityTarget ?? 0.85;
      if ((actualTarget - expectedTarget).abs() > 0.001) return false;
      if (settings.maxRetries != expected.maxRetries) return false;
    }
    final actualProcs = settings.documentProcessors.toSet();
    final expectedProcs = expected.documentProcessors.toSet();
    if (actualProcs.length != expectedProcs.length ||
        !actualProcs.containsAll(expectedProcs)) {
      return false;
    }
    return true;
  }

  @override
  bool operator ==(Object other) =>
      identical(this, other) ||
      other is SmartPreset &&
          runtimeType == other.runtimeType &&
          id == other.id;

  @override
  int get hashCode => id.hashCode;

  @override
  String toString() => 'SmartPreset($id: $title)';
}
