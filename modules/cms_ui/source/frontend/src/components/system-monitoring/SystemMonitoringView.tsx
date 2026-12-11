import React from 'react';
import { Tabs } from '@cloudscape-design/components';
import DeviceStatusOverview from '../iot/DeviceStatusOverview';
import DeviceClientList from '../iot/DeviceClientList';
import DeviceRetainMessageList from '../iot/DeviceRetainMessageList';
import DeviceRuleList from '../iot/DeviceRuleList';
import DeviceLogTrace from '../iot/DeviceLogTrace';
import OTAManagement from '../iot/OTAManagement';
// DeviceTopicList, DeviceSubscriptionList, DeviceAlarmList removed — iot_api_function
// not behind API Gateway; screens would throw after phase1 (spec
// 2026-10-26-fi-screens-fix-batch Group 6).

const SystemMonitoringView: React.FC = () => {
  const [activeTabId, setActiveTabId] = React.useState('overview');

  const tabs = [
    {
      id: 'overview',
      label: 'Status Overview',
      content: <DeviceStatusOverview />
    },
    {
      id: 'connections',
      label: 'Connected Devices',
      content: <DeviceClientList />
    },
    {
      id: 'messages',
      label: 'Message Analytics',
      content: <DeviceRetainMessageList />
    },
    {
      id: 'rules',
      label: 'Rules & Processing',
      content: <DeviceRuleList />
    },
    {
      id: 'logs',
      label: 'Diagnostics & Logging',
      content: <DeviceLogTrace />
    },
    {
      id: 'ota',
      label: 'OTA Updates',
      content: <OTAManagement />
    }
  ];

  return (
    <Tabs
      activeTabId={activeTabId}
      onChange={({ detail }) => setActiveTabId(detail.activeTabId)}
      tabs={tabs}
    />
  );
};

export default SystemMonitoringView;
