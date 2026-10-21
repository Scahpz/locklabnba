import React from 'react';
import { Flame, GitCompare } from 'lucide-react';
import PageTabs, { useTabParam } from '@/components/common/PageTabs';
import Trends from '@/pages/Trends';
import Compare from '@/pages/Compare';

// /trends — player trends & hot streaks, plus side-by-side comparison as a tab.
export default function TrendsHub() {
  const [tab, setTab] = useTabParam('trends', ['trends', 'compare']);
  const tabs = (
    <PageTabs
      value={tab}
      onChange={setTab}
      tabs={[
        { key: 'trends',  label: 'Trends & Streaks', short: 'Trends', icon: Flame },
        { key: 'compare', label: 'Compare Players',  short: 'Compare', icon: GitCompare },
      ]}
    />
  );
  return (
    <div className="space-y-4 sm:space-y-5">
      {tabs}
      {tab === 'compare' ? <Compare /> : <Trends />}
    </div>
  );
}
